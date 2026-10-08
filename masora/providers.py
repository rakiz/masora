"""`code` anchor provider over a cppgraph graph store (FORMAT.md §4; MASORA_DESIGN.md §5.2, §5.4, §11, §12.4).

Reads the cppgraph SQLite index (`<repo>/.cppgraph/*.graph.db`, store schema
v5: `files`/`symbols`/`edges`/`meta`) read-only. The store schema-version gate
accepts ONLY the exact version `SCHEMA_VERSION` the reader was learned
against — missing, unparsable, older or newer rows make the store unavailable
(`unknown` shadows + `W-IDX-GRAPH` naming the seen version, §6.2). The anchor
identity is the SCIP
symbol string exactly as FORMAT.md records it (opaque-but-structured): matched
verbatim against `symbols.symbol`, never decomposed. Fingerprints per §5.2/§5.4:
definition = sha256 of the whitespace/comment-normalized source of the
definition range (`symbols.line`..`symbols.end_line` inclusive, 0-indexed; a
graph without body extents — stock binary, no `end_line` — hashes the single
definition line), edge set = sha256 of the sorted callee SCIP strings from
`calls` edges only. Neighbour snapshot per §12.4: 1-hop callers ∪ callees,
identity → that neighbour's edge-set hash.

Graph-behind-HEAD policy (§5.2 — the tool refuses fingerprints from a graph
behind HEAD): availability is decided once per index build in
`cppgraph_registry`, for ALL code anchors — the graph's recorded
`source_commit` must equal the `--repo` git HEAD. Not per-anchor, because the
registry contract has no per-anchor availability channel (a callable returning
None means `not_found`, which would guess `stale` instead of shadowing with
`unknown`) and §5.2 refuses a stale graph wholesale: re-index with cppgraph.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from .index import normalize_source
from .sync import git_env, run_git

SCHEMA_VERSION = 5
# The symbol-identity format is the spine of the masora<->cppgraph coupling:
# anchors embed these strings verbatim into the base's event files, which
# outlive any graph rebuild, so the format is versioned exactly like the store
# schema. Format 1 = the legacy format (every store predating the meta row).
SYMBOL_FORMAT = 1
RESOLVE_CAP = 8
_LIKE_ESCAPES = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})


@dataclass(frozen=True)
class Resolution:
    """`resolve(ref)` outcome (MASORA_DESIGN.md §11): resolved | ambiguous | not_found."""

    status: str
    identity: str | None = None
    candidates: tuple[str, ...] = ()


# The v1 replay whitelist (DESIGN-replay-recheck-same-as.md §2.3): named after
# cppgraph's REAL read-only surface. `find`-style lookups are capped and can be
# ambiguous above the resolve cap, so they are not replayable; a stored
# `proof_query.tool` outside this set reports `unsupported` and flows through
# the honest two-step, never a refusal.
REPLAY_TOOLS = frozenset({"cppgraph.who_calls", "cppgraph.what_it_calls"})


@dataclass(frozen=True)
class ReplayResult:
    """`replay(tool, args, expect)` outcome (DESIGN-replay-recheck-same-as.md §2.3).

    `result` is the normalized result set (exact SCIP symbol strings, set
    semantics), present whenever the query actually evaluated over a
    discovered store — None for `unavailable`/`unsupported`/`not_found`.
    """

    outcome: str  # match | mismatch | not_found | unavailable | unsupported
    result: frozenset[str] | None = None


@dataclass(frozen=True)
class GraphHandle:
    """Read-only handle over one graph.db: provenance + provenance meta."""

    db: Path
    conn: sqlite3.Connection
    meta: dict[str, str]

    @property
    def source_commit(self) -> str | None:
        return self.meta.get("source_commit") or None


@dataclass(frozen=True)
class CppgraphRegistry:
    """The two `code` registry entries plus provenance (MASORA_DESIGN.md §5.2).

    `fingerprints`/`edges` are None when the provider is unavailable
    (`unknown` shadows, §6.2); `reason` states why — None when available or
    when the absence is deliberate/silent (no graph store, `no_cppgraph`).
    """

    fingerprints: Callable[[str, str], str | None] | None
    edges: Callable[[str, str], dict | None] | None
    db: Path | None
    graph_commit: str | None
    reason: str | None
    _handle: GraphHandle | None = None

    @property
    def available(self) -> bool:
        return self.fingerprints is not None

    def resolve(self, ref: str) -> Resolution | None:
        """§11 `resolve(ref)`: exact SCIP symbol match, else case-insensitive substring.

        None when the registry is unavailable; `not_found` when no symbol
        matches; `ambiguous` with the candidate exact identities when several
        do (FORMAT.md §6: the note writes nothing and re-invokes with one).
        """
        if self._handle is None:
            return None
        return resolve_identity(self._handle, ref)

    def replay(self, tool: str, args: dict, expect: dict) -> ReplayResult:
        """§11 `replay(tool, args, expect)` for structural proof queries (DESIGN-replay-recheck-same-as.md §2.3).

        Reads the graph store DIRECTLY — uncapped, test callers included — so
        the replayed result covers the same edge universe the fingerprints
        hash. Gated on `available`, not on the raw handle, so replay inherits
        the behind-HEAD refusal exactly like fingerprints (§5.2 freshness
        discipline): a found-but-stale store reports `unavailable`, never a
        stale answer. `not_found` when the queried symbol is absent from the
        store (a definitive failure at verify time); `unsupported` for a
        registered prefix whose query this provider does not implement;
        `unavailable` when no graph store is open. Comparison per FORMAT.md
        §4 `expect.op`.
        """
        if not self.available:
            return ReplayResult("unavailable")
        if tool not in REPLAY_TOOLS:
            return ReplayResult("unsupported")
        symbol = args.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            return ReplayResult("unsupported")
        row = self._handle.conn.execute(
            "SELECT id FROM symbols WHERE symbol = ?", (symbol,)
        ).fetchone()
        if row is None:
            return ReplayResult("not_found")
        if tool == "cppgraph.who_calls":
            result = callers_of(self._handle, row[0])
        else:
            result = callees_of(self._handle, row[0])
        if expect_holds(expect, result):
            return ReplayResult("match", result)
        return ReplayResult("mismatch", result)

    def close(self) -> None:
        if self._handle is not None:
            self._handle.conn.close()


def discover_graph_db(repo: Path) -> Path | None:
    """Newest `*.graph.db` under `<repo>/.cppgraph/` (cppgraph's newest-wins rule).

    The repo directory itself is the anchor — never a parent walk — so a
    foreign graph cannot answer for this checkout.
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


def open_graph(db: Path) -> GraphHandle | None:
    """Read-only handle, or None when the file is not a usable cppgraph store.

    Compatibility wrapper over `_open_graph`: usable = readable as SQLite,
    carrying `symbols(symbol, file_id, line)`, `edges(kind, src_id, dst_id)`
    and `meta`, with a `schema_version` meta row exactly equal to
    SCHEMA_VERSION (see the gate there). `end_line` predates v3 and reads as
    NULL there (no body extent).
    """
    handle, _reason = _open_graph(db)
    return handle


def _open_graph(db: Path) -> tuple[GraphHandle | None, str | None]:
    """Handle + refusal reason (None handle = unusable; None reason = silent).

    Schema-version gate: ONLY the exact version this reader was learned
    against (`SCHEMA_VERSION`) is accepted — a missing, unparsable, older or
    newer row all refuse, each with a reason naming the seen version (an old
    reader must not misread another format, mirroring cppgraph's own
    `GraphStore._check_schema_compat`). The caller turns the reason into
    `W-IDX-GRAPH` / unavailability; nothing is ever guessed.
    """
    try:
        conn = sqlite3.connect(f"file:{quote(str(db))}?mode=ro", uri=True)
    except sqlite3.Error:
        return None, None
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        conn.execute("SELECT symbol, file_id, line FROM symbols LIMIT 1").fetchone()
        conn.execute("SELECT kind, src_id, dst_id FROM edges LIMIT 1").fetchone()
    except sqlite3.Error:
        conn.close()
        return None, None
    raw = meta.get("schema_version")
    if raw is None:
        conn.close()
        return None, (
            f"{db} carries no schema_version meta row (this build reads store schema"
            f" {SCHEMA_VERSION} exactly) — re-index with cppgraph; code anchors report unknown"
        )
    try:
        version = int(raw)
    except ValueError:
        conn.close()
        return None, (
            f"{db} has an unparsable schema_version {raw!r} (this build reads store schema"
            f" {SCHEMA_VERSION} exactly) — re-index with cppgraph; code anchors report unknown"
        )
    if version != SCHEMA_VERSION:
        conn.close()
        direction = "newer" if version > SCHEMA_VERSION else "older"
        return None, (
            f"{db} was built by a {direction} cppgraph (store schema_version {version}, this"
            f" build reads schema {SCHEMA_VERSION} exactly) — re-index with cppgraph;"
            " code anchors report unknown"
        )
    # Symbol-identity format gate: the anchor identities embedded in the
    # base's event files are matched verbatim against `symbols.symbol`, so a
    # format this reader was not learned against must not pass silently. A
    # missing row is a legacy store — always format 1 (existing graphs in the
    # wild carry no such row and must keep reading).
    raw_format = meta.get("symbol_format")
    if raw_format is not None:
        try:
            seen_format = int(raw_format)
        except ValueError:
            conn.close()
            return None, (
                f"{db} has an unparsable symbol_format {raw_format!r} (this build reads symbol"
                f" format {SYMBOL_FORMAT} exactly) — re-index with cppgraph; code anchors"
                " report unknown"
            )
        if seen_format != SYMBOL_FORMAT:
            conn.close()
            direction = "newer" if seen_format > SYMBOL_FORMAT else "older"
            return None, (
                f"{db} was built with a {direction} symbol format (store symbol_format"
                f" {seen_format}, this build reads format {SYMBOL_FORMAT} exactly) —"
                " re-index with cppgraph; code anchors report unknown"
            )
    return GraphHandle(db=db, conn=conn, meta=meta), None


def cppgraph_registry(
    repo: Path, *, cppgraph: Path | None = None, no_cppgraph: bool = False
) -> CppgraphRegistry:
    """The default `code` entries for both provider registries (MASORA_DESIGN.md §5.2, §6.2).

    `cppgraph` points at an explicit graph.db (the CLI `--cppgraph` flag),
    None auto-discovers `<repo>/.cppgraph/*.graph.db`; `no_cppgraph` forces
    file-only. Unavailable with a stated `reason` when a found or explicitly
    given store is unusable or its indexed commit does not match the repo HEAD
    (§5.2: re-index first → `unknown` shadows); a missing store and
    `no_cppgraph` are silent (cppgraph is optional).
    """
    if no_cppgraph:
        return CppgraphRegistry(None, None, None, None, None)
    db = cppgraph if cppgraph is not None else discover_graph_db(repo)
    if db is None:
        return CppgraphRegistry(None, None, None, None, None)
    if not db.is_file():
        return CppgraphRegistry(None, None, None, None, f"--cppgraph path is not a file: {db}")
    handle, version_reason = _open_graph(db)
    if handle is None:
        return CppgraphRegistry(
            None,
            None,
            None,
            None,
            version_reason
            or f"{db} is not a readable cppgraph store (unreadable, or built by a newer cppgraph)",
        )
    commit = handle.source_commit
    head = repo_head(repo)
    if commit is None or head is None:
        return CppgraphRegistry(
            None,
            None,
            db,
            commit,
            f"cannot verify {db} is current (indexed commit: {commit or 'none'},"
            f" HEAD: {head or 'none'}) — code anchors report unknown",
            handle,
        )
    if commit != head:
        return CppgraphRegistry(
            None,
            None,
            db,
            commit,
            f"{db} was indexed at {commit[:12]} but HEAD is {head[:12]}"
            " — re-index with cppgraph; code anchors report unknown (MASORA_DESIGN.md §5.2)",
            handle,
        )
    root = repo.resolve()

    def fingerprint(kind: str, identity: str) -> str | None:
        if kind != "code":
            return None
        return definition_fingerprint(handle, root, identity)

    def edge_snapshot(kind: str, identity: str) -> dict | None:
        if kind != "code":
            return None
        return edge_snapshot_of(handle, identity)

    return CppgraphRegistry(fingerprint, edge_snapshot, db, commit, None, handle)


def _calls_neighbours(handle: GraphHandle, symbol_id: int, *, incoming: bool) -> frozenset[str]:
    """Distinct SCIP strings on the other end of the symbol's `calls` edges.

    `incoming=True` (who_calls) yields the CALLERS (`dst_id = symbol`, other
    ends are `src_id`); `incoming=False` (what_it_calls) yields the CALLEES —
    the same sorted callee universe `_edge_set_hash` hashes. Direct store read:
    no cap, no test filtering, no default limit.
    """
    other, column = ("src_id", "dst_id") if incoming else ("dst_id", "src_id")
    rows = handle.conn.execute(
        f"SELECT DISTINCT s.symbol FROM edges e JOIN symbols s ON s.id = e.{other}"
        f" WHERE e.kind = 'calls' AND e.{column} = ?",
        (symbol_id,),
    ).fetchall()
    return frozenset(row[0] for row in rows)


def callers_of(handle: GraphHandle, symbol_id: int) -> frozenset[str]:
    """`cppgraph.who_calls` normalizer: the set of caller SCIP strings (§2.3)."""
    return _calls_neighbours(handle, symbol_id, incoming=True)


def callees_of(handle: GraphHandle, symbol_id: int) -> frozenset[str]:
    """`cppgraph.what_it_calls` normalizer: the set of callee SCIP strings (§2.3)."""
    return _calls_neighbours(handle, symbol_id, incoming=False)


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


def resolve_identity(handle: GraphHandle, ref: str) -> Resolution:
    """Symbol resolution over the graph store (MASORA_DESIGN.md §11 `resolve`).

    Exact `symbols.symbol` match first; otherwise a case-insensitive substring
    search (LIKE wildcards escaped), deterministic by symbol order: a single
    candidate resolves, several are ambiguous (candidates capped at
    RESOLVE_CAP), none is not_found.
    """
    row = handle.conn.execute("SELECT symbol FROM symbols WHERE symbol = ?", (ref,)).fetchone()
    if row is not None:
        return Resolution("resolved", row[0])
    pattern = f"%{ref.translate(_LIKE_ESCAPES)}%"
    rows = handle.conn.execute(
        "SELECT symbol FROM symbols WHERE symbol LIKE ? ESCAPE '\\' ORDER BY symbol LIMIT ?",
        (pattern, RESOLVE_CAP + 1),
    ).fetchall()
    if not rows:
        return Resolution("not_found")
    if len(rows) > RESOLVE_CAP:
        return Resolution("ambiguous", candidates=tuple(r[0] for r in rows[:RESOLVE_CAP]))
    if len(rows) == 1:
        return Resolution("resolved", rows[0][0])
    return Resolution("ambiguous", candidates=tuple(r[0] for r in rows))


def definition_fingerprint(handle: GraphHandle, root: Path, identity: str) -> str | None:
    """sha256 of the normalized definition-range source (MASORA_DESIGN.md §5.4).

    The range is `symbols.line`..`symbols.end_line` inclusive (0-indexed); a
    stock graph without body extents hashes the definition line alone. A symbol
    missing from the graph, or a definition whose file is missing/escaping the
    checkout, is None (`not_found` — fails to match, §6.2).
    """
    row = handle.conn.execute(
        "SELECT s.line, s.end_line, f.path"
        " FROM symbols s LEFT JOIN files f ON f.id = s.file_id"
        " WHERE s.symbol = ?",
        (identity,),
    ).fetchone()
    if row is None:
        return None
    line, end_line, rel = row
    if line is None or rel is None:
        return None
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    end = end_line if end_line is not None else line
    if line < 0 or line >= len(lines) or end < line or end >= len(lines):
        return None
    source = "\n".join(lines[line : end + 1])
    return hashlib.sha256(normalize_source(source).encode("utf-8")).hexdigest()


def edge_snapshot_of(handle: GraphHandle, identity: str) -> dict | None:
    """`{edges, neighbours}` per FORMAT.md §4 (suspect snapshot, MASORA_DESIGN.md §12.4).

    `edges` is the symbol's own edge-set hash; `neighbours` maps each 1-hop
    caller ∪ callee (calls edges) to its edge-set hash, self excluded.
    """
    row = handle.conn.execute("SELECT id FROM symbols WHERE symbol = ?", (identity,)).fetchone()
    if row is None:
        return None
    symbol_id = row[0]
    neighbours: dict[str, str] = {}
    for direction in ("src_id", "dst_id"):
        other = "dst_id" if direction == "src_id" else "src_id"
        for (nid,) in handle.conn.execute(
            f"SELECT DISTINCT {other} FROM edges WHERE kind = 'calls' AND {direction} = ?",
            (symbol_id,),
        ):
            if nid == symbol_id:
                continue
            symbol = handle.conn.execute(
                "SELECT symbol FROM symbols WHERE id = ?", (nid,)
            ).fetchone()
            if symbol is not None and symbol[0] not in neighbours:
                neighbours[symbol[0]] = _edge_set_hash(handle, nid)
    return {
        "edges": _edge_set_hash(handle, symbol_id),
        "neighbours": dict(sorted(neighbours.items())),
    }


def _edge_set_hash(handle: GraphHandle, symbol_id: int) -> str:
    """sha256 of the sorted distinct callee SCIP strings from `calls` edges (§5.4)."""
    rows = handle.conn.execute(
        "SELECT DISTINCT s.symbol FROM edges e JOIN symbols s ON s.id = e.dst_id"
        " WHERE e.kind = 'calls' AND e.src_id = ? ORDER BY s.symbol",
        (symbol_id,),
    ).fetchall()
    return hashlib.sha256("\n".join(r[0] for r in rows).encode("utf-8")).hexdigest()
