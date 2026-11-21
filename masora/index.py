"""SQLite index: full-rebuild persistence of §6.2 statuses + FTS5 (MASORA_DESIGN.md §6.2, §8).

The index is disposable: only a full rebuild (drop + recreate) is implemented
and the DB must be safe to delete at any time. Location is one index per base
× code repo: `<masora_home>/indexes/<base-slug>/<repo-slug>-<path-hash>.db`.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote
from uuid import uuid4

from . import config, fold, gitctx, resolve
from .checker import FILENAME_RE, check_base, discover_event_files
from .diagnostics import (
    E_GRAPH_ABSENT,
    E_IDX_CORRUPT,
    E_IDX_NOINDEX,
    E_IDX_QUERY,
    E_IDX_REPO,
    E_IDX_WRITE,
    E_KEYED_LAYER,
    E_YAML,
    W_CTX_DEGRADED,
    W_IDX_CORRUPT,
    W_IDX_GRAPH,
    CheckFailure,
    Diag,
)
from .fold import Event
from .frontmatter import load_frontmatter
from .schema import EventRecord, validate_event
from .sync import SyncError, _tombstone_pairs, git_env, run_git
from .ulid import is_ulid

SCHEMA_VERSION = "9"

DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE lineages (
    lineage TEXT PRIMARY KEY,
    displayed TEXT,
    resolution TEXT NOT NULL,
    verification TEXT NOT NULL,
    suspect INTEGER NOT NULL,
    doubted INTEGER NOT NULL,
    pending INTEGER NOT NULL,
    unknown INTEGER NOT NULL,
    unanchored INTEGER NOT NULL,
    off_version INTEGER NOT NULL,
    context_ordering TEXT NOT NULL,
    alias_of TEXT,
    home TEXT
);
CREATE TABLE versions (
    version TEXT PRIMARY KEY,
    lineage TEXT NOT NULL,
    refuted INTEGER NOT NULL,
    summary TEXT NOT NULL,
    statement TEXT NOT NULL,
    source TEXT NOT NULL,
    name TEXT,
    effort TEXT,
    relation TEXT,
    established_commit TEXT,
    layer INTEGER NOT NULL DEFAULT 1,
    origin TEXT,
    entry_kind TEXT,
    task_id TEXT,
    revision TEXT,
    error_class TEXT,
    reprocase TEXT
);
CREATE INDEX versions_by_lineage ON versions (lineage);
CREATE TABLE anchors (
    version TEXT NOT NULL,
    provider TEXT NOT NULL,
    identity TEXT NOT NULL,
    fingerprint TEXT NOT NULL
);
CREATE INDEX anchors_by_version ON anchors (version);
CREATE VIRTUAL TABLE search USING fts5(
    summary,
    statement,
    lineage UNINDEXED,
    version UNINDEXED
);
CREATE VIRTUAL TABLE questions USING fts5(
    question,
    version UNINDEXED,
    question_ordinal UNINDEXED
);
CREATE VIRTUAL TABLE keywords USING fts5(
    keyword,
    version UNINDEXED,
    keyword_ordinal UNINDEXED
);
"""

SEARCH_SQL = """
SELECT search.lineage, search.version, search.summary, lineages.displayed,
       lineages.resolution, lineages.verification, lineages.suspect,
       lineages.doubted, lineages.pending, lineages.unknown, lineages.unanchored,
       versions.refuted, versions.relation, lineages.off_version,
       lineages.context_ordering, lineages.alias_of, bm25(search)
FROM search JOIN lineages ON lineages.lineage = search.lineage
JOIN versions ON versions.version = search.version
WHERE search MATCH ?
ORDER BY bm25(search), search.lineage, search.version
"""

QUESTIONS_SQL = """
SELECT version, question FROM questions WHERE questions MATCH ?
ORDER BY version, question_ordinal
"""

KEYWORDS_SQL = """
SELECT version, keyword FROM keywords WHERE keywords MATCH ?
ORDER BY version, keyword_ordinal
"""

CONTENT_BY_VERSION_SQL = """
SELECT search.lineage, search.version, search.summary, lineages.displayed,
       lineages.resolution, lineages.verification, lineages.suspect,
       lineages.doubted, lineages.pending, lineages.unknown, lineages.unanchored,
       versions.refuted, versions.relation, lineages.off_version,
       lineages.context_ordering, lineages.alias_of, NULL
FROM search JOIN lineages ON lineages.lineage = search.lineage
JOIN versions ON versions.version = search.version
WHERE search.version = ?
"""

MATCH_ALL_SQL = """
SELECT search.lineage, search.version, search.summary, lineages.displayed,
       lineages.resolution, lineages.verification, lineages.suspect,
       lineages.doubted, lineages.pending, lineages.unknown, lineages.unanchored,
       versions.refuted, versions.relation, lineages.off_version,
       lineages.context_ordering, lineages.alias_of, NULL
FROM lineages JOIN search ON search.version = COALESCE(
    lineages.displayed,
    (SELECT versions.version FROM versions WHERE versions.lineage = lineages.lineage
     ORDER BY versions.version DESC LIMIT 1)
)
JOIN versions ON versions.version = search.version
ORDER BY search.lineage
"""

# The effective version per lineage — the DEFAULT search filter's keep set
# (§6.2 recall filtering): the displayed version, or the newest version for
# `none` lineages (negative knowledge stays findable, the facts rule).
EFFECTIVE_SQL = """
SELECT lineages.lineage, COALESCE(
    lineages.displayed,
    (SELECT versions.version FROM versions WHERE versions.lineage = lineages.lineage
     ORDER BY versions.version DESC LIMIT 1)
)
FROM lineages
"""


def _hit_from_row(
    row: tuple, matched_questions: tuple[str, ...], matched_keywords: tuple[str, ...] = ()
) -> SearchHit:
    return SearchHit(
        lineage=row[0],
        version=row[1],
        summary=row[2],
        displayed=row[3],
        resolution=row[4],
        verification=row[5],
        suspect=bool(row[6]),
        doubted=bool(row[7]),
        pending=bool(row[8]),
        unknown=bool(row[9]),
        unanchored=bool(row[10]),
        refuted=bool(row[11]),
        relation=row[12],
        off_version=bool(row[13]),
        context_ordering=row[14],
        alias_of=row[15],
        rank=row[16] if isinstance(row[16], float) else float("inf"),
        matched_questions=matched_questions,
        matched_keywords=matched_keywords,
    )


# Word characters only, unicode-aware: everything an FTS5 MATCH expression
# treats as syntax (quotes, parens, `*`, `:`, `^`, `-`, `+`, …) is dropped.
_TERM_RE = re.compile(r"\w+", re.UNICODE)

# LIKE escaping for the symbol-identity substring fallback: a user-typed
# fragment containing `\`, `%` or `_` must match literally, never as a
# wildcard (the same translation the cppgraph provider's ref resolver uses).
_LIKE_ESCAPES = str.maketrans({"\\": "\\\\", "%": "\\%", "_": "\\_"})

# Maximum number of terms taken from one user query (a wall of text becomes a
# giant AND — every term matching nothing kills the whole query).
MAX_QUERY_TERMS = 16


def _fts_group_expression(query: str) -> str:
    """One OR-group: word tokens as quoted prefix terms (implicit AND)."""
    return " ".join(f'"{token}"*' for token in _TERM_RE.findall(query)[:MAX_QUERY_TERMS])


def fts_match_expression(query: str) -> str:
    """Build the FTS5 MATCH expression for a user query SAFELY.

    The query is reduced to its word tokens (`C++` → `c`, `a.b` → `a b`,
    apostrophes and FTS syntax characters dropped) and each token becomes a
    quoted prefix term (`"tok"*`) — an implicit AND of prefix matches. Quoting
    makes every remaining token syntax-free (`"AND"`, `"OR"` are literals), so
    an ordinary natural-language or code-identifier query can never raise; a
    group with no word tokens matches nothing. A top-level ` OR ` (case-
    insensitive) is honoured as the FTS operator between escaped groups — the
    one operator kept, because hiding it silently ANDs the alternatives. A
    query with no searchable terms yields an empty expression — the caller
    returns no hits instead of raising.
    """
    groups = [
        _fts_group_expression(group) for group in re.split(r"\s+OR\s+", query, flags=re.IGNORECASE)
    ]
    return " OR ".join(group for group in groups if group)


def search_index(db: Path, query: str, any_version: bool = False) -> list[SearchHit]:
    """The capped, ranked hits of `search_index_capped` (the common case)."""
    return search_index_capped(db, query, any_version)[0]


def search_index_capped(
    db: Path, query: str, any_version: bool = False
) -> tuple[list[SearchHit], int, int]:
    """Run the FTS query over THREE tables — the content (summary + statement),
    the per-question and the per-keyword tables — and union the hits by
    version; raises IndexingError for missing/corrupt index. Every hit carries
    the distinct matched questions and keywords (ordinal order), the hit
    version's own git relation and its lineage's
    `off_version`/`context_ordering` stamps. The DEFAULT result filter keeps
    hits on the lineage's effective version (the displayed version, the newest
    for `none` lineages — negative knowledge stays findable, §6.2); the
    explicit `any_version` mode keeps hits on EVERY ACTIVE version instead —
    for archaeology of off-train knowledge, each hit reporting its own
    context. Refuted versions are never hits in any_version mode (refuted
    archaeology belongs to a future history tool). The `*` query is the
    match-all sentinel: it bypasses FTS and enumerates every indexed lineage
    once as its effective version (mode-independent), with no matched
    questions/keywords. In EVERY mode, hits on an actively-aliased lineage
    (a `same-as` alias, `alias_of` non-null) are HIDDEN from the result —
    the duplicate's knowledge displays from its canonical lineage (owner
    §6.5) — and reported in the returned `hidden_dupes` count, which the
    caller renders as the "N more matched, deduplicated" note;
    `masora explain` reaches them on demand.

    The user query is never passed to FTS raw — `fts_match_expression` builds
    a quoted prefix-term expression from it (a natural-language or
    code-identifier query degrades to a possibly-empty match, never a syntax
    error). Results are ranked by bm25 (best first; question/keyword-only hits
    rank after content hits), CAPPED at `SEARCH_CAP` hits and the returns are
    `(hits, total_matches, hidden_dupes)` — the caller reports the omitted
    count (SPEC: every cap is reported).
    """
    if not query.strip():
        raise IndexingError(Diag("error", E_IDX_QUERY, "empty FTS query"))
    if not db.is_file():
        raise IndexingError(
            Diag("error", E_IDX_NOINDEX, f"no index at {db} — build it with masora index")
        )
    conn = _open_index(db)
    try:
        if query.strip() == "*":
            try:
                rows = conn.execute(MATCH_ALL_SQL).fetchall()
            except sqlite3.DatabaseError as exc:
                # the sentinel query itself is fixed and valid — any DB failure
                # here is corruption, not query syntax
                raise IndexingError(_corrupt_diag(db, str(exc))) from exc
            hits = sorted(
                (_hit_from_row(r, ()) for r in rows), key=lambda h: (h.lineage, h.version)
            )
            visible = [h for h in hits if h.alias_of is None]
            return visible, len(visible), len(hits) - len(visible)
        expression = fts_match_expression(query)
        if not expression:
            return [], 0, 0
        try:
            rows = conn.execute(SEARCH_SQL, (expression,)).fetchall()
            question_rows = conn.execute(QUESTIONS_SQL, (expression,)).fetchall()
            keyword_rows = conn.execute(KEYWORDS_SQL, (expression,)).fetchall()
        except sqlite3.OperationalError as exc:
            raise IndexingError(Diag("error", E_IDX_QUERY, f"invalid FTS query: {exc}")) from exc
        except sqlite3.DatabaseError as exc:
            raise IndexingError(_corrupt_diag(db, str(exc))) from exc
        questions_by_version: dict[str, list[str]] = {}
        for version, question in question_rows:
            questions_by_version.setdefault(version, []).append(question)
        keywords_by_version: dict[str, list[str]] = {}
        for version, keyword in keyword_rows:
            keywords_by_version.setdefault(version, []).append(keyword)
        versions = set(questions_by_version) | set(keywords_by_version)
        hits: dict[str, SearchHit] = {}
        for r in rows:
            hits[r[1]] = _hit_from_row(
                r,
                tuple(questions_by_version.get(r[1], [])),
                tuple(keywords_by_version.get(r[1], [])),
            )
        for version in versions - set(hits):
            row = conn.execute(CONTENT_BY_VERSION_SQL, (version,)).fetchone()
            if row is not None:
                hits[version] = _hit_from_row(
                    row,
                    tuple(questions_by_version.get(version, [])),
                    tuple(keywords_by_version.get(version, [])),
                )
        if any_version:
            hits = {v: h for v, h in hits.items() if not h.refuted}
        else:
            effective = dict(conn.execute(EFFECTIVE_SQL).fetchall())
            hits = {v: h for v, h in hits.items() if h.version == effective.get(h.lineage)}
    finally:
        conn.close()
    hidden = sum(1 for h in hits.values() if h.alias_of is not None)
    hits = {v: h for v, h in hits.items() if h.alias_of is None}
    ranked = sorted(hits.values(), key=lambda h: (h.rank, h.lineage, h.version))
    return ranked[:SEARCH_CAP], len(ranked), hidden


def search_symbol_capped(
    db: Path, symbol: str, any_version: bool = False
) -> tuple[list[SearchHit], int, int]:
    """Find the claims anchored to a symbol name — the no-cppgraph fallback.

    Matches the anchors table's `identity` column (for the `code` provider the
    exact SCIP symbol string an anchor recorded at write time): the exact
    string first, a substring (LIKE `%…%`) fallback when nothing matches
    exactly — a name fragment finds the full identity. The matched versions'
    hits render exactly like FTS hits (same `SearchHit`, same result filter):
    the DEFAULT mode keeps each lineage's effective version, `any_version`
    keeps every active version and never returns refuted ones. Pure index
    SQL — no graph store, no event-file reads. An unknown symbol is no
    matches, never an error; a blank name matches nothing. Returns
    `(hits, total_matches, hidden_dupes)` capped at `SEARCH_CAP` like the
    FTS path; hits on an actively-aliased lineage are HIDDEN and counted in
    `hidden_dupes` (same-as dedup, owner §6.5 — see `search_index_capped`).
    """
    if not symbol.strip():
        return [], 0, 0
    if not db.is_file():
        raise IndexingError(
            Diag("error", E_IDX_NOINDEX, f"no index at {db} — build it with masora index")
        )
    conn = _open_index(db)
    try:
        versions = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT version FROM anchors WHERE identity = ? ORDER BY version",
                (symbol,),
            ).fetchall()
        ]
        if not versions:
            like = "%" + symbol.translate(_LIKE_ESCAPES) + "%"
            versions = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT version FROM anchors WHERE identity LIKE ? ESCAPE '\\'"
                    " ORDER BY version",
                    (like,),
                ).fetchall()
            ]
        hits: dict[str, SearchHit] = {}
        for version in versions:
            row = conn.execute(CONTENT_BY_VERSION_SQL, (version,)).fetchone()
            if row is not None:
                hits[version] = _hit_from_row(row, ())
        if any_version:
            hits = {v: h for v, h in hits.items() if not h.refuted}
        else:
            effective = dict(conn.execute(EFFECTIVE_SQL).fetchall())
            hits = {v: h for v, h in hits.items() if h.version == effective.get(h.lineage)}
    finally:
        conn.close()
    hidden = sum(1 for h in hits.values() if h.alias_of is not None)
    ranked = sorted(
        (h for h in hits.values() if h.alias_of is None), key=lambda h: (h.lineage, h.version)
    )
    return ranked[:SEARCH_CAP], len(ranked), hidden


def search_symbol(db: Path, symbol: str, any_version: bool = False) -> list[SearchHit]:
    """The uncapped-common-case alias of `search_symbol_capped` (like `search_index`)."""
    return search_symbol_capped(db, symbol, any_version)[0]


# The keyed layer-2 filter fields (docs/FORMAT_AMENDMENT_LAYER2.md): the
# read-back key `(task_id, revision, error_class)` plus the provenance
# filters `origin`/`entry_kind`. `reprocase` is indexed but is NOT a filter —
# it carries no reference semantics (REDWOOD_INTEGRATION.md item 12).
LAYER2_FILTER_FIELDS = ("origin", "entry_kind", "task_id", "revision", "error_class")

_LAYER2_SQL_TEMPLATE = """
SELECT search.lineage, search.version, search.summary, lineages.displayed,
       lineages.resolution, lineages.verification, lineages.suspect,
       lineages.doubted, lineages.pending, lineages.unknown, lineages.unanchored,
       versions.refuted, versions.relation, lineages.off_version,
       lineages.context_ordering, lineages.alias_of, NULL,
       versions.layer, versions.origin, versions.entry_kind, versions.task_id,
       versions.revision, versions.error_class, versions.reprocase
FROM lineages JOIN search ON search.version = COALESCE(
    lineages.displayed,
    (SELECT versions.version FROM versions WHERE versions.lineage = lineages.lineage
     ORDER BY versions.version DESC LIMIT 1)
)
JOIN versions ON versions.version = search.version
WHERE versions.layer = 2{filters}{match}
ORDER BY search.lineage
"""


def _validate_layer2_filters(filters: Mapping[str, str]) -> list[tuple[str, str]]:
    """Keyed-filter validation (E-KEYED-LAYER): only the documented fields,
    each a non-empty string — a malformed filter is refused, never loosely
    matched."""
    unknown = sorted(set(filters) - set(LAYER2_FILTER_FIELDS))
    if unknown:
        raise IndexingError(
            Diag(
                "error",
                E_KEYED_LAYER,
                f"unknown layer-2 filter field(s) {unknown} — allowed:"
                f" {sorted(LAYER2_FILTER_FIELDS)}",
            )
        )
    clauses: list[tuple[str, str]] = []
    for name in LAYER2_FILTER_FIELDS:
        if name not in filters:
            continue
        value = filters[name]
        if not isinstance(value, str) or not value.strip():
            raise IndexingError(
                Diag("error", E_KEYED_LAYER, f"layer-2 filter {name!r} must be a non-empty string")
            )
        clauses.append((name, value))
    return clauses


def search_layer2_capped(
    db: Path, filters: Mapping[str, str], query: str | None = None
) -> tuple[list[SearchHit], int, int]:
    """The keyed layer-2 lookup (docs/FORMAT_AMENDMENT_LAYER2.md): layer-2
    entries on their lineages' EFFECTIVE versions, filtered by equality on
    the passed `(origin?, entry_kind?, task_id?, revision?, error_class?)`
    and — when a query is given — AND-ed with the content FTS match. Empty
    filters with no query enumerate every layer-2 entry. Refuted versions
    are never hits; hits on an actively-aliased lineage are HIDDEN and
    counted in the returned `hidden_dupes` (the same-as dedup rule). Ranked
    by lineage/version (no bm25 — a keyed lookup is an equality probe, not a
    search), capped at `SEARCH_CAP` with the omitted count reported. A
    malformed filter raises E-KEYED-LAYER."""
    if not db.is_file():
        raise IndexingError(
            Diag("error", E_IDX_NOINDEX, f"no index at {db} — build it with masora index")
        )
    clauses = _validate_layer2_filters(filters)
    where = "".join(f" AND versions.{name} = ?" for name, _ in clauses)
    params: list[str] = [value for _, value in clauses]
    match = ""
    if query is not None and query.strip() and query.strip() != "*":
        expression = fts_match_expression(query)
        if not expression:
            return [], 0, 0
        match = " AND search MATCH ?"
        params.append(expression)
    sql = _LAYER2_SQL_TEMPLATE.format(filters=where, match=match)
    conn = _open_index(db)
    try:
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise IndexingError(Diag("error", E_IDX_QUERY, f"invalid FTS query: {exc}")) from exc
        except sqlite3.DatabaseError as exc:
            raise IndexingError(_corrupt_diag(db, str(exc))) from exc
    finally:
        conn.close()
    hits = [h for h in (_layer2_hit_from_row(r) for r in rows) if not h.refuted]
    hidden = sum(1 for h in hits if h.alias_of is not None)
    visible = [h for h in hits if h.alias_of is None]
    visible.sort(key=lambda h: (h.lineage, h.version))
    return visible[:SEARCH_CAP], len(visible), hidden


def _layer2_hit_from_row(row: tuple) -> SearchHit:
    return SearchHit(
        lineage=row[0],
        version=row[1],
        summary=row[2],
        displayed=row[3],
        resolution=row[4],
        verification=row[5],
        suspect=bool(row[6]),
        doubted=bool(row[7]),
        pending=bool(row[8]),
        unknown=bool(row[9]),
        unanchored=bool(row[10]),
        refuted=bool(row[11]),
        relation=row[12],
        off_version=bool(row[13]),
        context_ordering=row[14],
        alias_of=row[15],
        layer=row[17],
        origin=row[18],
        entry_kind=row[19],
        task_id=row[20],
        revision=row[21],
        error_class=row[22],
        reprocase=row[23],
    )


class IndexingError(Exception):
    def __init__(self, diag: Diag):
        super().__init__(diag.message)
        self.diag = diag


@dataclass
class ParsedEvent:
    record: EventRecord
    anchors: tuple[resolve.AnchorData, ...]
    snapshots: dict | None
    statement: str
    questions: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()


@dataclass
class IndexResult:
    db_path: Path | None
    statuses: tuple[resolve.LineageStatus, ...] = ()
    version_count: int = 0
    diags: list[Diag] = field(default_factory=list)
    base_head: str | None = None
    graph_commit: str | None = None
    graph_db: Path | None = None

    @property
    def lineage_count(self) -> int:
        return len(self.statuses)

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


@dataclass(frozen=True)
class SearchHit:
    lineage: str
    version: str
    summary: str
    displayed: str | None
    resolution: str
    verification: str
    suspect: bool
    doubted: bool
    pending: bool
    unknown: bool
    unanchored: bool
    refuted: bool = False
    relation: str | None = None
    off_version: bool = False
    context_ordering: str = "exact"
    # The same-as alias (DESIGN-replay-recheck-same-as.md §4): the canonical
    # LINEAGE ULID when the hit's lineage is actively aliased — such hits
    # are HIDDEN from search results (owner §6.5) and surface only in the
    # deduplicated omitted count; explain/history reach them on demand.
    alias_of: str | None = None
    rank: float = float("inf")
    matched_questions: tuple[str, ...] = ()
    matched_keywords: tuple[str, ...] = ()
    # Layer-2 marking (docs/FORMAT_AMENDMENT_LAYER2.md): populated on keyed
    # layer-2 hits, defaults on every other hit path (layer 1).
    layer: int = 1
    origin: str | None = None
    entry_kind: str | None = None
    task_id: str | None = None
    revision: str | None = None
    error_class: str | None = None
    reprocase: str | None = None

    @property
    def flags(self) -> str:
        names = [
            n
            for n, v in (
                ("suspect", self.suspect),
                ("doubted", self.doubted),
                ("pending", self.pending),
                ("unknown", self.unknown),
                ("unanchored", self.unanchored),
                ("off-version", self.off_version),
            )
            if v
        ]
        return ",".join(names) or "-"

    @property
    def context_suffix(self) -> str:
        """The hit version's OWN context rendered compactly (§6.2): its
        establishing relation when proven — a hit never borrows another
        version's context. The lineage's degraded ordering renders once, on
        the lineage header (`search_result_lines`), not per hit."""
        return f" [established: {self.relation}]" if self.relation else ""

    @property
    def layer2_provenance_line(self) -> str:
        """The layer-2 provenance line rendered under a keyed hit
        (docs/FORMAT_AMENDMENT_LAYER2.md): the writing pipeline, the entry
        kind and the keyed-read-back key, plus the reprocase reference when
        recorded. `revision` is displayed as the attribution it is — never
        probed as a git SHA, never a ranking input."""
        parts = [f"layer2: origin={self.origin} entry_kind={self.entry_kind}"]
        parts.append(f"task_id={self.task_id} revision={self.revision}")
        parts.append(f"error_class={self.error_class}")
        if self.reprocase:
            parts.append(f"reprocase={self.reprocase}")
        return " ".join(parts)


# Search result cap (SPEC: results may be capped, but every cap is reported).
SEARCH_CAP = 20


def search_omitted_line(omitted: int, query: str) -> str:
    """The cap report appended to CLI/MCP search output when hits were cut."""
    return f"... {omitted} more — masora search '{query}'"


def search_dedup_line(hidden: int) -> str:
    """The dedup report for hits HIDDEN because their lineage is aliased by a
    `same-as` (owner §6.5): never rendered as results, only as a count —
    explain/history reach an aliased lineage on demand."""
    return (
        f"... {hidden} more matched, deduplicated — lineages aliased by same-as are hidden"
        " from search (masora explain reaches them)"
    )


def search_result_lines(hits: list[SearchHit]) -> list[str]:
    """The shared CLI/MCP result rendering: the count header, one group per
    lineage (status tuple + the lineage-level `[context: degraded]` marker,
    then per-hit version lines with their own `[established: …]` context)
    and the `details:` tail — CLI and MCP stay identical."""
    grouped: dict[str, list[SearchHit]] = {}
    for hit in hits:
        grouped.setdefault(hit.lineage, []).append(hit)
    lines = [f"{len(hits)} match(es) in {len(grouped)} lineage(s)"]
    for lineage, group in grouped.items():
        first = group[0]
        header = f"{lineage} [{first.resolution} {first.verification} flags: {first.flags}]"
        # context_ordering is a PER-LINEAGE state — it renders once, here.
        if first.context_ordering == "degraded":
            header += " [context: degraded]"
        lines.append(header)
        for hit in group:
            lines.append(f"  {hit.version} {hit.summary}{hit.context_suffix}")
            if hit.layer == 2:
                lines.append(f"    {hit.layer2_provenance_line}")
            for question in hit.matched_questions:
                lines.append(f"    matched question: {question}")
            for keyword in hit.matched_keywords:
                lines.append(f"    matched keyword: {keyword}")
        lines.append(f"details: masora explain {lineage}")
    return lines


# The list_stale row-predicate flags: each flag is a filter
# WITHIN the listed population — it narrows, never widens (a flag can never
# surface a row the unfiltered list would not show).
STALE_FLAGS = (
    "stale",
    "restored",
    "unknown",
    "degraded",
    "suspect",
    "doubted",
    "pending",
    "unanchored",
    "off-version",
)


@dataclass(frozen=True)
class StaleRow:
    """One indexed lineage as the list-stale surface reads it.

    `home` is the founder file's parent directory AS RECORDED (filter-only —
    never rendered); `head` is the displayed version's summary, truncated
    like the search hit headers. `ordering` is the lineage's
    `context_ordering` (`exact` | `degraded`).
    """

    lineage: str
    displayed: str | None
    resolution: str
    verification: str
    suspect: bool
    doubted: bool
    pending: bool
    unknown: bool
    unanchored: bool
    off_version: bool
    ordering: str
    home: str | None
    head: str


def list_stale_rows(db: Path) -> list[StaleRow]:
    """Every indexed lineage as a `StaleRow`, lineage order; raises
    IndexingError for a missing/corrupt index (like the search readers)."""
    conn = _open_index(db)
    try:
        rows = conn.execute(
            "SELECT lineage, displayed, resolution, verification, suspect, doubted, pending,"
            " unknown, unanchored, off_version, context_ordering, home FROM lineages"
            " ORDER BY lineage"
        ).fetchall()
        heads: dict[str, str] = {}
        for row in rows:
            if row[1] is not None:
                found = conn.execute(
                    "SELECT summary FROM versions WHERE version = ?", (row[1],)
                ).fetchone()
                heads[row[0]] = found[0][:60] if found and found[0] else ""
    finally:
        conn.close()
    return [
        StaleRow(
            lineage=row[0],
            displayed=row[1],
            resolution=row[2],
            verification=row[3],
            suspect=bool(row[4]),
            doubted=bool(row[5]),
            pending=bool(row[6]),
            unknown=bool(row[7]),
            unanchored=bool(row[8]),
            off_version=bool(row[9]),
            ordering=row[10],
            home=row[11],
            head=heads.get(row[0], ""),
        )
        for row in rows
    ]


def stale_omitted_line(omitted: int) -> str:
    """The cap report appended when an explicit `limit` cut the list-stale
    rows (SPEC: every cap is reported)."""
    return f"... {omitted} more stale lineage(s) — raise --limit to list them"


def _stale_flag_matches(row: StaleRow, flag: str) -> bool:
    """The flag → row predicate (see `stale_result_lines` for the truth
    table); an unrecognized flag matches nothing — fail-closed, though both
    callers validate before reaching here."""
    if flag == "degraded":
        return row.ordering == "degraded"
    if flag == "off-version":
        return row.off_version
    if flag in ("stale", "restored", "unknown"):
        return row.resolution == flag
    return {
        "suspect": row.suspect,
        "doubted": row.doubted,
        "pending": row.pending,
        "unanchored": row.unanchored,
    }.get(flag, False)


def stale_result_lines(
    rows: list[StaleRow],
    flag: str | None = None,
    zone: str | None = None,
    limit: int | None = None,
) -> list[str]:
    """The shared MCP/CLI list-stale rendering: the §12.16(f)/(g)
    two-list body — `re-check (N):` and `not applicable here (N):` — with the
    optional filters applied in a fixed order.

    The population filter runs FIRST, unchanged: a lineage leaves only when
    its resolution is current/none WITHOUT a degraded ordering — the no-arg
    body is byte-identical to the unfiltered surface. Then the optional
    `flag`, a ROW PREDICATE within that population (never widens): the truth
    table is stale/restored/unknown → the resolution; degraded → the context
    ordering (a degraded off-version row may surface in BOTH lists —
    documented overlap); suspect/doubted/pending/unanchored → their boolean
    column within the listed rows (a flag can never resurrect a
    current-resolution row the unfiltered list skips); off-version → the
    not-applicable list. Then the optional `zone`: a case-folded substring
    against the home directory as recorded — full relpath or basename; rows
    with no home never match. Finally the optional `limit` caps the RENDERED
    rows (re-check rows first) and the omitted count is appended via
    `stale_omitted_line`; absent, the lists are unlimited. The home column is
    filter-only — never rendered.
    """
    population: list[StaleRow] = []
    for row in rows:
        if row.resolution in ("current", "none") and row.ordering != "degraded":
            continue
        population.append(row)
    if flag is not None:
        population = [row for row in population if _stale_flag_matches(row, flag)]
    if zone is not None:
        needle = zone.casefold()
        population = [
            row
            for row in population
            if row.home is not None
            and (needle in row.home.casefold() or needle in PurePosixPath(row.home).name.casefold())
        ]
    if not population:
        return ["no stale lineages"]
    recheck: list[str] = []
    not_applicable: list[str] = []
    for row in population:
        flags = (
            ",".join(
                name
                for name, value in (
                    ("suspect", row.suspect),
                    ("doubted", row.doubted),
                    ("pending", row.pending),
                    ("unknown", row.unknown),
                    ("unanchored", row.unanchored),
                    ("off-version", row.off_version),
                )
                if value
            )
            or "-"
        )
        line = (
            f"{row.lineage} [{row.resolution} {row.verification} flags: {flags}]"
            f" {row.displayed or '-'} {row.head}".rstrip()
        )
        if row.ordering == "degraded":
            line += " [context: degraded]"
        if row.off_version:
            not_applicable.append(line)
        else:
            recheck.append(line)
    total = len(recheck) + len(not_applicable)
    if limit is not None:
        recheck = recheck[: max(limit, 0)]
        not_applicable = not_applicable[: max(limit - len(recheck), 0)]
    lines = []
    if recheck:
        lines.append(f"re-check ({len(recheck)}):")
        lines.extend(recheck)
    if not_applicable:
        lines.append(f"not applicable here ({len(not_applicable)}):")
        lines.extend(not_applicable)
    if limit is not None:
        omitted = total - len(recheck) - len(not_applicable)
        if omitted:
            lines.append(stale_omitted_line(omitted))
    return lines


def index_dir_for(base_dir: Path) -> Path:
    """The indexes directory of a base: `indexes/<base-dir-slug>-<path-hash>/`.

    The directory name carries a digest of the base's ABSOLUTE PATH (M8), not
    just the basename: two same-named bases in different homes must never
    share (or overwrite) an index. NOTE: the digest changed the directory
    names — indexes built before this change remain on disk as orphans and
    are simply never read again (every reader treats a missing index as "no
    index": E-IDX-NOINDEX / an auto rebuild); the index is disposable, old
    directories can be deleted at will.
    """
    resolved = base_dir.resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    return config.indexes_root() / f"{config.slug(resolved.name) or 'index'}-{digest}"


def index_db_path(base_dir: Path, repo: Path) -> Path:
    repo_root = repo.resolve()
    digest = hashlib.sha256(str(repo_root).encode("utf-8")).hexdigest()[:12]
    repo_key = f"{config.slug(repo_root.name) or 'index'}-{digest}"
    return index_dir_for(base_dir) / f"{repo_key}.db"


def file_fingerprint_provider(repo: Path) -> resolve.FingerprintFn:
    """`file` anchors: sha256 of the whitespace/comment-normalized content (§5.2, §12.7).

    Identity is a repo-relative path, optionally `path#section` (the section is
    ignored in v1). A missing or escaping file is not_found.
    """
    root = repo.resolve()

    def fingerprint(kind: str, identity: str) -> str | None:
        if kind != "file":
            return None
        path = (root / identity.split("#", 1)[0]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        return hashlib.sha256(normalize_source(text).encode("utf-8")).hexdigest()

    return fingerprint


def normalize_source(text: str) -> str:
    """Whitespace/comment-normalized content (MASORA_DESIGN.md §5.2).

    Terminated `/* … */` block comments (inline or spanning lines) are removed,
    then blank lines and full-line `//`/`#` comments are dropped and whitespace
    runs collapsed; an unterminated `/*` is content, not a comment.
    """
    without_blocks = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    lines = []
    for raw in without_blocks.splitlines():
        line = " ".join(raw.split())
        if not line or line.startswith(("//", "#")):
            continue
        lines.append(line)
    return "\n".join(lines)


def build_index(
    base_dir: Path,
    repo: Path,
    *,
    fingerprints: Mapping[str, resolve.FingerprintFn | None] | None = None,
    edge_snapshots: Mapping[str, resolve.EdgeSnapshotFn | None] | None = None,
    db_path: Path | None = None,
    no_cppgraph: bool = False,
) -> IndexResult:
    """Full rebuild from the base tree; raises IndexingError on unusable inputs.

    Without injected registries the defaults ship the `file` provider plus the
    `code` provider from `masora/cppgraph.py` (the `cppgraph fingerprints`
    spawn; `no_cppgraph` forces file-only). The graph's indexed commit is
    exposed on the result and in the index meta (MASORA_DESIGN.md §5.2).
    """
    if not repo.is_dir():
        raise IndexingError(
            Diag("error", E_IDX_REPO, f"--repo path is not an existing directory: {repo}")
        )
    from .cppgraph import repo_head

    db = db_path if db_path is not None else index_db_path(base_dir, repo)
    check = check_base(base_dir)
    diags = list(check.diags)
    if check.errors:
        return IndexResult(db_path=db, diags=diags)
    _report_corrupt(db, diags)
    parsed = _parse_events(base_dir, diags)
    tombstoned = _tombstone_ulids(base_dir)
    graph_commit: str | None = None
    graph_seen_commit: str | None = None
    graph_db: Path | None = None
    registry = None
    if fingerprints is None:
        from .cppgraph import ProviderUnavailable, cppgraph_registry

        registry = cppgraph_registry(repo, no_cppgraph=no_cppgraph)
        if registry.available:
            graph_commit = registry.graph_commit
            graph_db = registry.db
        # M1: the observed graph source_commit is stored even when the registry
        # is UNAVAILABLE (graph behind HEAD, spawn failure, …) — under a
        # separate meta key, so the staleness axis can distinguish "built
        # without a usable graph" from "the graph was re-indexed since".
        graph_seen_commit = registry.graph_commit
        file_provider = file_fingerprint_provider(repo)
        fingerprints = {"file": file_provider, "code": registry.fingerprints}
        if edge_snapshots is None:
            edge_snapshots = {"code": registry.edges}
        if (
            registry.reason is not None
            and registry.code not in (None, E_GRAPH_ABSENT)
            and _has_code_anchors(parsed)
        ):
            diags.append(Diag("warning", W_IDX_GRAPH, registry.reason))
    try:
        line = gitctx.asking_line(repo)
        prober = gitctx.RelationProber(repo, line)
        # M2: one fingerprint/edge evaluation per (provider, identity) per
        # build — compose_outcomes runs for the degraded counterfactual AND
        # again inside resolve_lineage; the memo shares those provider calls.
        memo_fp, memo_edges = resolve.memoized(dict(fingerprints), dict(edge_snapshots or {}))
        try:
            entries = _resolve_all(
                parsed,
                tombstoned,
                memo_fp,
                memo_edges,
                _pending_ids(parsed, base_dir),
                prober,
            )
        except ProviderUnavailable as exc:
            if registry is None:
                raise
            # The spawn broke MID-build (the probe succeeded): re-evaluate
            # the whole build with the code provider disabled — a None
            # fingerprint would read as not_found and guess `stale`.
            diags.append(Diag("warning", W_IDX_GRAPH, f"{exc} — code anchors report unknown"))
            memo_fp, memo_edges = resolve.memoized(
                {"file": file_fingerprint_provider(repo), "code": None}, {"code": None}
            )
            entries = _resolve_all(
                parsed,
                tombstoned,
                memo_fp,
                memo_edges,
                _pending_ids(parsed, base_dir),
                prober,
            )
    finally:
        if registry is not None:
            registry.close()
    version_count = sum(len(entry.claims) for entry in entries)
    degraded = [entry for entry in entries if entry.ordering == "degraded"]
    if degraded:
        diags.append(
            Diag(
                "warning",
                W_CTX_DEGRADED,
                f"{len(degraded)} lineage(s) resolve with a degraded context ordering — a"
                " version's git context is unprovable (shallow clone, missing object or the"
                " probe budget) and the displayed selection could change if it were provable;"
                " rebuild the index from a full clone (or raise the probe budget)",
            )
        )
    head = _base_head(base_dir)
    try:
        _write_db(
            db,
            entries,
            head,
            repo_head(repo),
            base_dir,
            repo,
            graph_commit,
            graph_db,
            graph_seen_commit,
        )
    except OSError as exc:
        raise IndexingError(
            Diag("error", E_IDX_WRITE, f"index location {db.parent} is not writable: {exc}")
        ) from exc
    return IndexResult(
        db_path=db,
        statuses=tuple(entry.status for entry in entries),
        version_count=version_count,
        diags=diags,
        base_head=head,
        graph_commit=graph_commit,
        graph_db=graph_db,
    )


def _has_code_anchors(parsed: list[ParsedEvent]) -> bool:
    return any(
        pe.record.kind == "claim" and any(a.provider == "code" for a in pe.anchors) for pe in parsed
    )


def _open_index(db: Path) -> sqlite3.Connection:
    """Read-only connection with the meta/schema check; any failure there is corruption."""
    try:
        conn = sqlite3.connect(f"file:{quote(str(db))}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise IndexingError(_corrupt_diag(db, str(exc))) from exc
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.Error as exc:
        conn.close()
        raise IndexingError(_corrupt_diag(db, str(exc))) from exc
    if row is None or row[0] != SCHEMA_VERSION:
        conn.close()
        stored = row[0] if row is not None else None
        stored_txt = f"stored {stored!r}" if stored is not None else "no schema_version meta row"
        why = f"schema version mismatch ({stored_txt}, this masora builds {SCHEMA_VERSION!r})"
        try:
            stored_newer = stored is not None and int(str(stored)) > int(SCHEMA_VERSION)
        except ValueError:
            stored_newer = False
        if stored_newer:
            why += (
                " — a newer stored version means the index was built by a newer"
                " masora: this looks like an outdated masora binary, update the"
                " install (git pull, then reinstall the tool — uv tool install"
                " or pipx reinstall)"
            )
        raise IndexingError(_corrupt_diag(db, why))
    return conn


FRESHNESS_TOLERANCE_S = 2.0


def index_stale(db: Path, base_dir: Path, repo: Path | None = None) -> bool | None:
    """True when the base or code state moved since the build (rebuild trigger, TODO line 46).

    Four axes: the stored meta (`base_head`, `repo_head`, `graph_commit`)
    compared against the current base HEAD, the `--repo` HEAD and the
    discovered graph store's indexed commit, plus filesystem freshness — the
    newest mtime across the base tree's event files and `deleted.toml` against
    the build moment (`built_at`, tolerance `FRESHNESS_TOLERANCE_S`), which
    catches UNCOMMITTED writes that move no HEAD (the live-rollout freeze). A
    comparison with an unknown side (pre-built_at index row, no `--repo`, no
    git HEAD, no discovered graph, no event files) is skipped; None only when
    nothing is comparable.
    """
    return _stale_reason(db, base_dir, repo)[0]


def index_stale_reason(db: Path, base_dir: Path, repo: Path | None = None) -> str | None:
    """The staleness reason sentence, or None when clean or nothing is comparable.

    Same four axes as `index_stale`; the reason flows into the W-IDX-STALE
    message (`masora search`, MCP `search`) — `masora facts` keeps the bare
    `stale_warning` boolean (no contract shape change).
    """
    return _stale_reason(db, base_dir, repo)[1]


def _stale_reason(
    db: Path, base_dir: Path, repo: Path | None = None
) -> tuple[bool | None, str | None]:
    stored = _stored_meta(db)
    from .cppgraph import discover_graph_db, fingerprint_document, repo_head

    checks: list[tuple[bool, str]] = []
    current_base = _base_head(base_dir)
    if stored.get("base_head") and current_base:
        moved = stored["base_head"] != current_base
        checks.append((moved, "base or code state moved since the index build (base HEAD changed)"))
    if repo is not None:
        current_repo = repo_head(repo)
        if stored.get("repo_head") and current_repo:
            moved = stored["repo_head"] != current_repo
            checks.append(
                (moved, "base or code state moved since the index build (code HEAD changed)")
            )
        doc = fingerprint_document(repo) if discover_graph_db(repo) is not None else None
        if doc is not None:
            current_graph = doc.get("graph_source_commit")
            if current_graph:
                built_usable = stored.get("graph_commit") or ""
                if built_usable:
                    # Built WITH a usable graph: compare it against the
                    # current one directly.
                    if built_usable != current_graph:
                        checks.append(
                            (
                                True,
                                "base or code state moved since the index build (the graph store was re-indexed)",
                            )
                        )
                else:
                    # Built WITHOUT a usable graph: the observed
                    # source_commit (separate meta key) tells "the graph
                    # became usable (or was re-indexed) later" apart from
                    # "no graph then, same store now" — the latter never
                    # cries wolf.
                    seen = stored.get("graph_seen_commit") or ""
                    if seen != current_graph:
                        reason = (
                            "the graph store changed since the index build "
                            "(built without a usable graph — it became usable or was re-indexed since)"
                        )
                        checks.append((True, reason))
    built = _built_at_epoch(stored)
    if built is not None:
        newest = _newest_event_mtime(base_dir)
        if newest is not None:
            fresh = newest > built + FRESHNESS_TOLERANCE_S
            checks.append(
                (
                    fresh,
                    "events written since the index build (uncommitted or unsynced writes move no git HEAD)",
                )
            )
    if not checks:
        return None, None
    stale = any(flag for flag, _ in checks)
    reason = next((why for flag, why in checks if flag), None)
    return stale, reason


def _built_at_epoch(stored: dict[str, str]) -> float | None:
    """The recorded build moment as an epoch float; None when absent/unparsable."""
    raw = stored.get("built_at")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _newest_event_mtime(base_dir: Path) -> float | None:
    """Newest mtime across the base tree's event files (`*.md`) and `deleted.toml`.

    One walk, no caching — bases are small markdown trees; `.git` is skipped
    like the checker does. None when the tree holds no comparable file.
    """
    newest: float | None = None
    for path in base_dir.rglob("*.md"):
        if ".git" in path.parts:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        newest = mtime if newest is None else max(newest, mtime)
    tombstone = base_dir / "deleted.toml"
    if tombstone.is_file():
        try:
            mtime = tombstone.stat().st_mtime
        except OSError:
            pass
        else:
            newest = mtime if newest is None else max(newest, mtime)
    return newest


def _stored_meta(db: Path) -> dict[str, str]:
    try:
        conn = sqlite3.connect(f"file:{quote(str(db))}?mode=ro", uri=True)
        try:
            return dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def index_rebuild_due(db: Path) -> bool:
    """True when the auto-build surfaces should REBUILD this index: it is
    missing, unreadable (no usable meta), or carries an OLDER schema version
    (the index is disposable — a version bump is a rebuild, not a
    migration). A NEWER stored schema is deliberately NOT rebuilt: an
    auto-rebuild would ping-pong with the newer install (each masora
    rewriting the other's index) — the caller's read then refuses it with
    E-IDX-CORRUPT and the outdated-binary hint instead."""
    if not db.is_file():
        return True
    stored = _stored_meta(db).get("schema_version")
    if stored is None:
        return True
    try:
        return int(stored) < int(SCHEMA_VERSION)
    except ValueError:
        return True


# The source-side rebuild budget (W2c): a per-INVOCATION wall clock checked
# BEFORE each db's build — never mid-build, so a started rebuild always
# finishes (the index is disposable, a killed build would just be rebuilt).
INDEX_REBUILD_BUDGET_S = 20.0


def reusable_index(base_dir: Path) -> tuple[Path, Path] | None:
    """An existing index built for THIS base against a real code repo.

    When a tool call omits `repo_root`, the fallback repo is the base dir
    itself — keying a SECOND index by the base directory and spending a
    duplicate probe budget, when one keyed by the actual code checkout
    already exists. This scans the base's index directory for a DB whose
    meta names this base_path and a living repo_path; the first match wins
    (one index per base × code repo). None when no such index exists — the
    caller keeps the legacy (base-keyed) behavior.
    """
    base_path = str(base_dir.resolve())
    for db in sorted(index_dir_for(base_dir).glob("*.db")):
        meta = _stored_meta(db)
        if meta.get("base_path") != base_path:
            continue
        repo_path = meta.get("repo_path") or ""
        if repo_path and Path(repo_path).is_dir():
            return db, Path(repo_path)
    return None


def _rebuild_indexes_for_base(
    base_dir: Path, *, budget: float = INDEX_REBUILD_BUDGET_S
) -> list[str]:
    """Rebuild every stale index keyed to this base — the source-side
    freshness step sync/gc run right after their own `--yes` mutation
    (MASORA_DESIGN.md §12; NOT drop, NOT compact, NOT the MCP writes).

    Discovery is this module's OWN scan over `index_dir_for(base_dir)`
    filtered on the stored meta's `base_path` and a LIVING `repo_path` —
    ALL matching dbs rebuild (unlike `reusable_index`, which stops at the
    first). The trigger per db is `index_stale_reason` — the same four-axis
    predicate the read surfaces warn with. The budget is per invocation and
    checked BEFORE each db: an exhausted budget (or any per-db failure)
    yields a best-effort one-line hint telling the human command to run —
    the caller prints the hints and NEVER lets them move an exit code.
    """
    base_path = str(base_dir.resolve())
    index_dir = index_dir_for(base_dir)
    if not index_dir.is_dir():
        return []
    deadline = time.monotonic() + budget
    hints: list[str] = []
    for db in sorted(index_dir.glob("*.db")):
        meta = _stored_meta(db)
        if meta.get("base_path") != base_path:
            continue
        repo_path = meta.get("repo_path") or ""
        repo = Path(repo_path)
        if not repo_path or not repo.is_dir():
            continue
        if time.monotonic() >= deadline:
            hints.append(
                f"index rebuild budget exhausted after {budget:g}s — some indexes are still"
                f" stale; run masora index <base-dir> --repo <path> to finish by hand"
            )
            break
        try:
            if index_stale_reason(db, base_dir, repo) is None:
                continue
            result = build_index(base_dir, repo)
            if result.errors:
                hints.append(
                    f"index rebuild failed for {db.name}: {result.errors[0].message} —"
                    " run masora index <base-dir> --repo <path> by hand"
                )
        except (IndexingError, OSError, sqlite3.Error) as exc:
            # build_index's operational raise surface: IndexingError (repo
            # missing, unwritable location), OSError (fs), sqlite3.Error
            # (the tmp-db writes in _write_db are not wrapped). Its logic
            # errors cannot escape for a base that passed this sync's/gc's
            # own check (fold invariants are pre-validated), so no broader
            # catch — a masora bug must stay visible, never become a hint.
            hints.append(
                f"index rebuild failed for {db.name}: {exc} — run"
                " masora index <base-dir> --repo <path> by hand"
            )
    return hints


def _report_corrupt(db: Path, diags: list[Diag]) -> None:
    if not db.is_file():
        return
    try:
        conn = sqlite3.connect(f"file:{quote(str(db))}?mode=ro", uri=True)
        try:
            conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        diags.append(
            Diag(
                "warning",
                W_IDX_CORRUPT,
                f"existing index {db} is unreadable — discarded and rebuilt (the index is disposable)",
            )
        )


def _corrupt_diag(db: Path, why: str) -> Diag:
    return Diag(
        "error",
        E_IDX_CORRUPT,
        f"index {db} is unusable: {why} — rebuild it with masora index",
    )


def _parse_events(base_dir: Path, diags: list[Diag]) -> list[ParsedEvent]:
    parsed: list[ParsedEvent] = []
    for path in discover_event_files(base_dir):
        rel = str(path.relative_to(base_dir))
        match = FILENAME_RE.match(path.name)
        if match is None:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            diags.append(Diag("error", E_YAML, f"file is not valid UTF-8: {exc}", rel))
            continue
        try:
            data = load_frontmatter(text, rel)
            record = validate_event(data, match.group("kind"), rel)
        except CheckFailure as exc:
            diags.append(exc.diag)
            continue
        anchors = (
            tuple(
                resolve.AnchorData(
                    provider=a["provider"],
                    identity=a["identity"],
                    fingerprint=a["fingerprint"],
                    snapshot=a.get("snapshot"),
                )
                for a in (data.get("anchors") or [])
            )
            if record.kind == "claim"
            else ()
        )
        parsed.append(
            ParsedEvent(
                record=record,
                anchors=anchors,
                snapshots=data.get("snapshots") if record.kind == "verify" else None,
                statement=data.get("statement") or "",
                questions=record.questions if record.kind == "claim" else (),
                keywords=record.keywords if record.kind == "claim" else (),
            )
        )
    return parsed


def _tombstone_ulids(base_dir: Path) -> set[str]:
    path = base_dir / "deleted.toml"
    if not path.exists():
        return set()
    try:
        pairs = _tombstone_pairs(path.read_bytes(), "index")
    except SyncError:
        return set()
    return {ulid for pair in pairs for ulid in pair}


def _pending_ids(parsed: list[ParsedEvent], base_dir: Path) -> frozenset[str]:
    published = _published_ids(base_dir)
    if published is None:
        return frozenset()
    return frozenset(pe.record.id for pe in parsed) - published


def _published_ids(base_dir: Path) -> set[str] | None:
    proc = run_git(
        ["git", "-C", str(base_dir), "ls-tree", "-r", "--name-only", "origin/main"],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    if proc is None or proc.returncode != 0:
        return None
    ids = set()
    for name in proc.stdout.splitlines():
        match = FILENAME_RE.match(name.rsplit("/", 1)[-1])
        if match and is_ulid(match.group("ulid")):
            ids.add(match.group("ulid"))
    return ids


def _base_head(base_dir: Path) -> str | None:
    proc = run_git(
        ["git", "-C", str(base_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        env=git_env(),
    )
    return proc.stdout.strip() if proc is not None and proc.returncode == 0 else None


@dataclass
class LineageEntry:
    """One lineage's resolved status plus the git context the build stamped.

    `relations` maps every claim version to its computed relation
    (`in_line`/`ahead`/`out_of_line`/`relation_unknown`, or None when
    unprovable); `ordering` is the lineage's counterfactual
    `context_ordering` (`exact` | `degraded`, MASORA_DESIGN.md §6.2).
    """

    status: resolve.LineageStatus
    claims: list[ParsedEvent]
    relations: dict[str, str | None]
    ordering: str


def _resolve_all(
    parsed: list[ParsedEvent],
    tombstoned: set[str],
    fingerprints: Mapping[str, resolve.FingerprintFn | None],
    edge_snapshots: Mapping[str, resolve.EdgeSnapshotFn | None],
    pending_ids: frozenset[str],
    prober: gitctx.RelationProber,
) -> tuple[LineageEntry, ...]:
    by_lineage: dict[str, list[ParsedEvent]] = {}
    for pe in parsed:
        if pe.record.id in tombstoned or pe.record.lineage in tombstoned:
            continue
        by_lineage.setdefault(pe.record.lineage, []).append(pe)
    results = []
    # The adapter runs ONCE per build: the prober carries the shared probe
    # memo and budget across lineages, and the ascending-lineage-id loop order
    # below makes the budget consumption deterministic (§6.2).
    # The base-wide founder set the same-as alias step resolves `canonical`
    # against (fold.py) — the build sees the whole base.
    founders = frozenset(
        lineage
        for lineage, events in by_lineage.items()
        if any(pe.record.kind == "claim" and pe.record.id == lineage for pe in events)
    )
    for lineage in sorted(by_lineage):
        events = by_lineage[lineage]
        claims = [pe for pe in events if pe.record.kind == "claim"]
        if not claims:
            continue
        versions = tuple(
            resolve.VersionData(
                id=pe.record.id, anchors=pe.anchors, unanchored=pe.record.unanchored
            )
            for pe in claims
        )
        fold_events = [_fold_event(pe) for pe in events]
        relations = prober.lineage_contexts(
            {pe.record.id: pe.record.timestamp_commit for pe in claims}
        )
        # The degraded counterfactual needs the fold's exact inputs; they are
        # recomputed here (pure, cheap) over the same events/claims the
        # resolution below folds — keep the derivations identical.
        activity = fold.resolve_activity(fold_events)
        outcomes = resolve.compose_outcomes(list(versions), fingerprints)
        founder = any(v.id == lineage for v in versions)
        eligible = [v.id for v in versions if v.id == lineage or founder]
        ordering = gitctx.context_ordering(
            lineage, fold_events, activity, eligible, outcomes, relations
        )
        status = resolve.resolve_lineage(
            lineage,
            versions,
            fold_events,
            fingerprints,
            edge_snapshots=edge_snapshots,
            pending_ids=pending_ids,
            contexts=relations,
            canonical_founders=founders,
        )
        results.append(
            LineageEntry(
                status=status,
                claims=claims,
                relations={v: c.relation for v, c in relations.items()},
                ordering=ordering,
            )
        )
    return tuple(results)


def _fold_event(pe: ParsedEvent) -> Event:
    r = pe.record
    timestamp = {"commit": r.timestamp_commit, "graph_commit": r.timestamp_graph_commit}
    return Event(
        id=r.id,
        kind=r.kind,
        lineage=r.lineage,
        targets=r.targets,
        source=r.source,
        canonical=r.canonical,
        verified_at=timestamp if r.kind == "verify" else None,
        recorded_at=timestamp if r.kind != "verify" else None,
        snapshots=pe.snapshots,
    )


def _write_db(
    db: Path,
    entries: tuple[LineageEntry, ...],
    head: str | None,
    repo_head: str | None,
    base_dir: Path,
    repo: Path,
    graph_commit: str | None = None,
    graph_db: Path | None = None,
    graph_seen_commit: str | None = None,
) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    # A UNIQUE temp name per build (pid + uuid): two concurrent builds must
    # never unlink each other's `.building` file (the fixed name did).
    tmp = db.with_name(f"{db.name}.{os.getpid()}.{uuid4().hex}.building")
    for suffix in ("", "-wal", "-shm"):
        Path(str(tmp) + suffix).unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(DDL)
        for entry in entries:
            status = entry.status
            # The lineage's home directory: the FOUNDER claim file's parent as
            # recorded in the base tree (PurePosixPath(rel).parent, no slug
            # rewrite), NULL on a founderless lineage. On a split lineage the
            # founder's directory wins. Filter-only (the list-stale zone
            # filter) — never rendered.
            founder = next(
                (
                    pe
                    for pe in entry.claims
                    if pe.record.kind == "claim" and pe.record.id == status.lineage
                ),
                None,
            )
            home = (
                PurePosixPath(founder.record.path).parent.as_posix()
                if founder is not None
                else None
            )
            conn.execute(
                "INSERT INTO lineages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    status.lineage,
                    status.displayed,
                    status.resolution,
                    status.verification,
                    int(status.suspect),
                    int(status.doubted),
                    int(status.pending),
                    int(status.unknown),
                    int(status.unanchored),
                    int(status.off_version),
                    entry.ordering,
                    status.alias_of,
                    home,
                ),
            )
            for claim in entry.claims:
                refuted = claim.record.id in status.refuted
                conn.execute(
                    "INSERT INTO versions (version, lineage, refuted, summary, statement,"
                    " source, name, effort, relation, established_commit,"
                    " layer, origin, entry_kind, task_id, revision, error_class, reprocase)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        claim.record.id,
                        status.lineage,
                        int(refuted),
                        claim.record.summary or "",
                        claim.statement,
                        claim.record.source or "",
                        claim.record.name,
                        claim.record.effort,
                        entry.relations.get(claim.record.id),
                        claim.record.timestamp_commit,
                        claim.record.layer,
                        claim.record.origin,
                        claim.record.entry_kind,
                        claim.record.task_id,
                        claim.record.revision,
                        claim.record.error_class,
                        claim.record.reprocase,
                    ),
                )
                for a in claim.anchors:
                    conn.execute(
                        "INSERT INTO anchors VALUES (?, ?, ?, ?)",
                        (claim.record.id, a.provider, a.identity, a.fingerprint),
                    )
                conn.execute(
                    "INSERT INTO search (summary, statement, lineage, version) VALUES (?, ?, ?, ?)",
                    (claim.record.summary or "", claim.statement, status.lineage, claim.record.id),
                )
                for ordinal, question in enumerate(claim.questions):
                    conn.execute(
                        "INSERT INTO questions (question, version, question_ordinal) VALUES (?, ?, ?)",
                        (question, claim.record.id, ordinal),
                    )
                for ordinal, keyword in enumerate(claim.keywords):
                    conn.execute(
                        "INSERT INTO keywords (keyword, version, keyword_ordinal) VALUES (?, ?, ?)",
                        (keyword, claim.record.id, ordinal),
                    )
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", SCHEMA_VERSION),
                ("base_path", str(base_dir.resolve())),
                ("repo_path", str(repo.resolve())),
                ("base_head", head or ""),
                ("repo_head", repo_head or ""),
                ("graph_commit", graph_commit or ""),
                # The DISCOVERED graph store's source_commit even when the
                # registry was unusable at build time (behind HEAD, schema
                # mismatch) — separate from `graph_commit` (the usable graph's
                # commit) so staleness can tell "built without a usable graph"
                # from "re-indexed since" (MASORA_DESIGN.md §12.16).
                ("graph_seen_commit", graph_seen_commit or ""),
                ("graph_db", str(graph_db) if graph_db else ""),
                ("built_at", datetime.now(UTC).replace(microsecond=0).isoformat()),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    os.replace(tmp, db)
