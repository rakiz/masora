# FORMAT.md amendment — layer 2: the redwood event/cause knowledge layer

Status: **ADOPTED** — the maintainer decided the previously-open points
(§7 records the rulings); the format rules below are applied to FORMAT.md
and enforced by `masora check` and the index. The governance rule
(docs/REDWOOD_INTEGRATION.md §3, item 11) is that this amendment lands HERE
first and redwood adapts.

## 1. Motivation and scope

Redwood (diagnostics triage) writes failure-signature knowledge into a Masora
base as a SECOND knowledge layer, semantically shaped as one entry = one
failure signature → mechanism → remedy → applicability + provenance
(redwood's `docs/masora_integration.md`). Its requirements: layer-2 entries
distinguishable from layer-1 fact/state claims at QUERY time (kind-marked),
filterable (source, re-validation on fix), a keyed read-back
`(task_id, revision, error_class)` answered through Masora's read surfaces
only, and write/read symmetry.

Settled context (maintainer-confirmed):

- **Layer 2 does not change Masora's core.** A layer-2 entry is an ordinary
  lineage: same fold, same append-only event files, same verify/refute/doubt
  lifecycle, same claim-version model, same `same-as` dedup. The amendment
  adds a marking and fields — never a parallel storage format, never a new
  event kind. Layer-2 lineages fold, anchor, dedup and resolve EXACTLY like
  layer 1.
- **Layer-2 claims may carry code anchors (SCIP strings) exactly like layer
  1**, enabling both directions of navigation: problem → causes → code
  (anchored symbols) and code → possible problems (suspect/stale fingerprints
  when the code moves). Redwood never invents anchors: until cppgraph
  resolves an id → symbol (its future `log_id_lookup`), redwood's entries are
  written UNANCHORED — the existing `unanchored` flag is their validity signal
  (FORMAT.md §4, §5.1), surfaced as `W-LAYER2-UNANCHORED` — and may be
  anchored later by a new claim version (new fingerprint set, same lineage).
- **Version stamps are inherited as-is**: `recorded_at`/`verified_at`
  `{commit, graph_commit, lines?}`, `established_relation`, `off_version`,
  `context_ordering` keep their exact semantics — layer-2 facts stay valid
  "on the code's history" like layer-1 facts. Redwood's `revision` (the
  failing revision of the problem) is a NEW, separate field and does NOT join
  the stamp (see §3).
- Redwood never writes automatically (human-gated selective writes, per
  docs/REDWOOD_INTEGRATION.md), never forges `source: human`, and introduces
  no redwood-owned schema inside a base.
- **Confirmed knowledge only.** Layer-2 entries are written ONLY for pannes
  that were understood AND fixed — there is NO `verdict` and NO `confidence`
  field. An investigation that ends without a confirmed fix writes nothing to
  the base; the writer's own ledger holds the interim state.

## 2. FORMAT.md §4 delta — shared field semantics (new rows)

Added to the shared-field table, claim-only, additive-optional; absence of
`layer` on any claim means layer 1, and every pre-existing event file stays
valid unchanged (layer-1 files keep `format_version: 1`; layer-2 files carry
`format_version: 2` — §2.1 below; §12.16(p) migration ruling: no in-place
data migration, indexes rebuild freely):

| Field | Type | Notes |
|---|---|---|
| `layer` | integer, optional, claim-only | `1` \| `2`. Absent ≡ `1`. `2` marks an event/cause entry (a failure-signature knowledge record) and REQUIRES the layer-2 provenance block below (`origin`, `entry_kind`, `task_id`, `revision`, `error_class` — all mandatory when `layer: 2`). No semantics in the fold, the anchors or lineage identity — the marking is query/injection metadata. A v2+ claim version of a layer-2 lineage must repeat the layer-2 fields (per-version content, like every claim field). |
| `origin` | string, claim-only, conditional | Mandatory iff `layer: 2`; forbidden otherwise. Non-empty single-line string, quoted; a writer-asserted identifier of the knowledge's producing pipeline — its first value is `redwood-bf-triage`. It lives ALONGSIDE `source`/`name`/`effort`, never instead: a layer-2 claim still carries the full unified provenance (`source: llm`, self-signed `name`, `effort`), and the rules "never forge `source: human`" and "declarative provenance, git history + PR review are the trust path" are unchanged (FORMAT.md §4). |
| `entry_kind` | enum, claim-only, conditional | Mandatory iff `layer: 2`; forbidden otherwise. `mechanism` \| `known_issue` \| `reprocase` — redwood's partition of failure knowledge. Named `entry_kind` (not `kind`): `kind` is the event kind and stays untouched. |
| `task_id` | string, claim-only, conditional | Mandatory iff `layer: 2`; forbidden otherwise. Non-empty quoted single-line string; the investigation/task identifier the entry came from. Part of the keyed read-back key. |
| `revision` | string, claim-only, conditional | Mandatory iff `layer: 2`; forbidden otherwise. Non-empty quoted single-line string; the FAILING revision of the problem itself (redwood-native — it names the code/binary state the failure was observed on, which may differ from the drafting commit of the claim). Opaque to Masora: never interpreted as a git SHA, never probed by `gitctx`, never a ranking or validity input (see §3). Part of the keyed read-back key. |
| `error_class` | string, claim-only, conditional | Mandatory iff `layer: 2`; forbidden otherwise. Non-empty quoted single-line string; the failure's error class. Part of the keyed read-back key. |
| `reprocase` | string, claim-only, optional | Non-empty quoted single-line string; the reprocase reference (redwood-native id — Masora does not resolve it, REDWOOD_INTEGRATION.md §3 item 12). Only meaningful when `layer: 2`; it is indexed for the keyed lookup but carries NO reference semantics — a `targets`-like resolution is never attempted. |

`verdict` and `confidence` DO NOT EXIST (maintainer ruling, §7 items 2–3):
layer-2 entries record confirmed, fixed knowledge only; hypotheses never
reach the base.

Redwood's `created_at` is **not** a new field: the entry's creation time is
the claim event's ULID (time-sortable) plus its `recorded_at` stamp — the
format deliberately has no timestamp field that could contradict the ULID
(MASORA_DESIGN.md §6.1); a human-readable `created_at` is derived for display.
Redwood's "tokens spent" maps onto the existing `cost_tokens` (economics
only, read against `name`), unchanged.

### Per-file format versioning (§2.1 — maintainer ruling 2026-10)

**A layer-2 event file carries `format_version: 2`; a layer-1 file carries
`format_version: 1`** — a PER-FILE version, exactly like the cppgraph facts
contract's conditional v3/v4 emission pattern: a base may mix v1 and v2 files,
nothing else about version 1 changes, and no existing data migrates.

Motivation: the base is SHARED — multiple masora installations on colleagues'
machines read it. With layer-2 files still announcing `format_version: 1`, an
old install rejected them with `E-SCHEMA: unknown field …` per layer-2 field
— noise. The version bump is the announcement instead: the schema layer
accepts majors `{1, 2}` (`SUPPORTED_FORMAT_VERSIONS`), a v2 file MUST carry
`layer: 2` with the complete mandatory block (so a v2 file is by construction
a layer-2 claim — the version gates it claim-only), a v1 file MUST NOT carry
any layer-2 field (the all-or-nothing rejection applies), and an OLD install
(supporting major 1 only) refuses a v2 file at the version gate with the one
clean `E-VERSION` refusal it already emits:

```
unsupported format_version 2 (supported majors: [1])
```

—the message names the seen value and the supported major, so the reader is
told exactly what to do: upgrade masora. Reading layer-2 entries therefore
REQUIRES an up-to-date masora; a v2 file's layer-2 fields are validated per
the committed rules (enums, single-line strings, claim-only, structural
rejection, evidence allowed as the backfill carrier).

### Fields per kind — claim row updated

`claim`: conditional requirement set grows by `layer`, `origin`, `entry_kind`,
`task_id`, `revision`, `error_class` (each mandatory iff `layer: 2`) and
`reprocase` (optional, iff `layer: 2`). For every other kind each new field is
FORBIDDEN (present, even as `null` → rejected).

### Cross-field rules (`check`), added

- `layer: 2` ⇒ `origin`, `entry_kind`, `task_id`, `revision`, `error_class`
  all present and well-formed; any of them present with `layer` absent or
  `1` is rejected (either the full marking or none of it — no half-marked
  entries, so a query-time filter can trust the marking) — `E-LAYER2-SCHEMA`.
- `layer: 2` + `class: structural` is rejected (`E-LAYER2-STRUCTURAL`): an
  event/cause entry records redwood's triage knowledge, not a replayable
  graph fact; the structural machinery (proof_query/replay) stays layer-1
  only. Whether a layer-2 entry with an independently resolvable proof should
  be admitted later is deferred with the rest of the structural question —
  fail-closed today.
- `layer: 2` + `class: decision` is rejected (same `E-LAYER2-STRUCTURAL`
  code): a panne's remedy is a FACT of what fixed it, never a design
  decision; a decision is layer-1 and carries its actuated reference in its
  own `evidence` list (FORMAT.md §5.1).
- `layer: 2` + `unanchored: true` is ALLOWED (the redwood no-invented-anchors
  posture — the ordinary `unanchored`/`unanchored_reason` rules apply
  unchanged, surfaced as `W-LAYER2-UNANCHORED`).
- `reprocase` present without `layer: 2` is rejected (same
  either-fully-marked rule).
- **Version coupling** (§2.1): `layer: 2` on a `format_version: 1` file is
  rejected, and `format_version: 2` on a file that is neither a claim
  carrying `layer: 2` with the full block nor a `class: decision` claim is
  rejected — both `E-LAYER2-SCHEMA`. (The decision class shares the version
  bump by the same pattern: a v1 file carrying `class: decision` is refused
  `E-VERSION` — FORMAT.md §5.1 — but a decision claim is NOT a layer-2
  entry.)

## 3. Semantic mapping (redwood shape → FORMAT vocabulary)

- **failure signature** → `summary` (the ≤ 120-character one-liner, injected
  verbatim — exactly the layer-1 rule).
- **mechanism (+ remedy)** → `statement` (the full statement; the remedy is
  part of the statement's prose or the free-form markdown body, which stays
  the long-form home). No new structural field splits them.
- **applicability (variants / workloads / revision window)** → free-form
  (maintainer ruling §7 item 4): `revision` (the failing revision, §2), the
  existing `questions`/`keywords` (the vocabulary a reader filters with —
  component/variant/workload names) and prose in `statement`. No structured
  variants/workloads/revision-window fields are added now; typed
  applicability can be negotiated later if a real need appears.
- **provenance** → split honestly across the existing axes plus the
  extension: writer nature in `source`/`name`/`effort` (redwood writes as
  `source: llm`, its model-signed `name` — `E-MCP-HUMAN` unchanged), the
  producing pipeline in `origin`, the triage analysis in `entry_kind`/
  `reprocase`, the cost in `cost_tokens`, the entry's time in the
  ULID/`recorded_at`.
- **Masora's resolution/verification axes vs the layer-2 marking** — they
  coexist, never override: resolution (`current|stale|restored|none` + the
  unknown shadow) comes only from anchor fingerprints + sel; verification
  (`verified(<source>)|unverified`) comes only from `.verify` events. A
  freshly written layer-2 entry is still `unverified` until a verify event
  records it; refuting it still produces the ordinary negative envelope.
  Re-validation on fix is the ordinary lifecycle: a fix that changes the
  entry's truth is a new claim version (new fingerprint set) or a refute —
  plus, when redwood revisits, a fresh gated write.
- **keyed read-back** `(task_id, revision, error_class)` → stored on the
  claim (§2), indexed in the SQLite index (§5), answered ONLY through
  Masora's read surfaces — filter parameters on `masora search` / the MCP
  `search` tool (§5). Never SQLite readers outside masora
  (REDWOOD_INTEGRATION.md §2 item 8, unchanged invariant).
- **write/read symmetry** → the gate's writes are ordinary claim events; the
  keyed filter and `masora search` read the same fold of the same index.
  What the gate wrote is what the lookup sees (pending events surface their
  `pending` flag exactly as today — a base-visible write that is not yet
  merged shows as pending, never invisible or silently trusted).

## 4. What does NOT change

- **The fold (FORMAT.md §6): no change at all.** The new fields are
  claim-only query metadata with no fold semantics — no new event kind, no
  new activity rule, no change to sel, resolution, verification, flags,
  `same-as`, the negative envelope or the closed enums. Layer-2 lineages
  fold like any other lineage; `restored`, `suspect`, `doubted`, `pending`
  and `stale` apply to them verbatim. The brute-force fold oracle is
  untouched (the fields do not enter `fold.py`'s inputs).
- **Append-only, provenance unification, no redwood-owned schema**: §1's
  frame; redwood writes through Masora's normal write path and the base's
  layout, naming, canonicalization and check rules apply as-is.
- **Version stamps**: `established_commit`/`established_relation`/
  `off_version`/`context_ordering` semantics are inherited unchanged.
  `revision`'s exact relation to them: it is an ATTRIBUTION of where the
  failure was observed, orthogonal to the establishment stamp — the claim's
  `recorded_at.commit` remains the only commit gitctx probes, the only
  ranking input, and the only thing `established_*` describes. A layer-2
  entry's `revision` may name a state older, newer, or entirely different
  from the establishing commit; no consistency rule connects them, and
  `check` (git-free) never compares them. Rendering: the keyed lookup
  displays `revision` alongside the `established:` context line, each
  labelled as what it is.

## 5. Index / FTS / read surfaces

- Index schema version is 8 (§12.16(p): rebuild, no migration). New columns
  on `versions`: `layer` (default 1), `origin`, `entry_kind`, `task_id`,
  `revision`, `error_class`, `reprocase` (NULL on layer-1 rows).
- FTS: the content FTS (summary + statement, questions/keywords union) is
  NOT diluted with the layer-2 fields (same discipline as the
  questions/keywords split). The layer-2 fields are filterable equality
  columns, not FTS terms; the keyed lookup may AND a content query on top.
- The keyed lookup is a FILTER on the existing read surfaces (maintainer
  ruling §7 item 5 — no dedicated tool): MCP `search` takes a `layer2`
  mapping `{origin?, entry_kind?, task_id?, revision?, error_class?}` and
  `masora search` the `--layer2`/`--layer2-origin`/`--layer2-entry-kind`/
  `--layer2-task-id`/`--layer2-revision`/`--layer2-error-class` flags;
  an empty filter enumerates every layer-2 entry, and a positional query
  ANDs the content FTS match. Hits render with the standard envelope plus a
  `layer2:` provenance line. A malformed filter (unknown field, empty value)
  is refused with `E-KEYED-LAYER` — fail-closed, never loosely matched.
  The INVARIANT is fixed: keyed read-back through Masora's read surfaces
  only.

## 6. cppgraph injection (`masora facts`) and backfill

- **Injection is layer-1 ONLY (maintainer ruling §7 item 1).** `masora facts`
  emits layer-2 entries NEVER — a layer-2 lineage produces no fact, and a
  pointer fact to a layer-2 canonical lineage is suppressed with it. Layer-2
  content is reachable through the keyed search filter and FTS only. Settled
  rule; no opt-in flag exists.
- **Backfill is a documented use case, not a new mechanism.** Redwood (or a
  human) may run retroactive analysis on PAST incidents already fixed and
  create layer-2 entries without a live investigation: the entry is an
  ordinary layer-2 claim, written through the normal gated write path, with
  the fix reference (commit / PR / test) recorded as free-string `evidence`
  items (v1 accepts free strings — the structured locator form stays
  reserved). `evidence` is consequently OPTIONAL on claims IFF `layer: 2`
  (the fix-reference carrier) or `class: decision` (MANDATORY there — the
  actuated decision reference, the decision class being the second legitimate
  evidence carrier; FORMAT.md §4, §5.1) and stays forbidden on every other
  layer-1 claim.
  Backfilled entries obey every other rule of this amendment: full provenance
  block, all-or-nothing marking, unanchored-until-resolvable, and the
  ordinary fold/lifecycle afterwards. This is the intended seeding path for a
  new base's layer 2.

## 7. Maintainer rulings on the previously-open items

1. **cppgraph injection** → option (a): layer-1 only, no opt-in (§6).
2. **`verdict` field** → REMOVED entirely: layer-2 entries are written only
   for pannes understood AND fixed — confirmed knowledge only, no
   hypotheses. An investigation without a confirmed fix writes nothing
   (redwood's own ledger holds the interim state).
3. **`confidence`** → removed with `verdict` (moot without it).
4. **Typed applicability** → stays free-form now (§3).
5. **Keyed lookup surface** → filter parameters on the existing
   `search`/MCP `search` tools, never a dedicated tool (§5).
6. **Layer-2 + structural** → rejected, fail-closed (§2); deferral of a
   replayable-proof variant stays deferred.
7. **Backfill** → documented use case via the ordinary write path and the
   free-string `evidence` field (§6).
8. **Layer-2 files announce themselves via a format version bump** → per-file
   versioning: layer-2 ⇒ `format_version: 2`, layer-1 ⇒ `format_version: 1`,
   mixed bases allowed, old readers get the clean unsupported-version refusal
   (§2.1).

## 8. Diagnostics codes

Implemented in `masora/diagnostics.py` and documented in
docs/TROUBLESHOOTING.md in the same change (`tests/test_docs.py` enforces the
two-way sync):

| Code | Meaning |
|---|---|
| `E-LAYER2-SCHEMA` *check* | The layer-2 marking is incomplete or ill-formed: `layer: 2` without a mandatory `origin`/`entry_kind`/`task_id`/`revision`/`error_class`, any layer-2 field present on a claim without `layer: 2` (either the full marking or none of it), any layer-2 field on a non-claim kind, `layer: 2` on a `format_version: 1` file, `format_version: 2` on a file that is not a full layer-2 claim (§2.1), `layer` outside 1/2, `entry_kind` outside the enum, or an empty/multi-line value where a non-empty single-line string is required. |
| `E-LAYER2-STRUCTURAL` *check* | `layer: 2` together with `class: structural` (an event/cause entry is never a replayable graph fact), or `layer: 2` together with `class: decision` (a panne's remedy is a fact of what fixed it, never a design decision — FORMAT.md §5.1). |
| `W-LAYER2-UNANCHORED` *check* | A layer-2 claim is written `unanchored` — permitted (redwood invents no anchors; the `unanchored` flag is the validity signal) but surfaced: the entry cannot participate in code→problem navigation until a later version anchors it. |
| `E-KEYED-LAYER` *search/mcp* | A keyed layer-2 lookup passed a malformed filter: an unknown filter field, or an empty/non-string value (`E-LAYER2-CONFIDENCE` was never implemented — its field was removed before adoption). |

## 9. Review checklist — redwood's requirements → satisfying section

| # | Redwood requirement (its `docs/masora_integration.md`) | Satisfied by |
|---|---|---|
| — | One entry = one failure signature: signature → mechanism → remedy → applicability + provenance | §3 (summary / statement / questions+keywords+revision) |
| — | Per-entry provenance: origin, kind, task_id, revision, error_class, created_at, reprocase ref, tokens | §2 (`origin`, `entry_kind`, `task_id`, `revision`, `error_class`, `reprocase`; created_at = ULID/recorded_at; tokens = `cost_tokens`; NO verdict/confidence — §7.2–7.3) |
| — | Layer-2 distinguishable at QUERY time (kind-marked) | §2 (`layer: 2` + `entry_kind`), §5 (indexed, keyed filter) |
| — | Filterable (source, re-validation on fix) | §5 (filters), §3 (re-validation = version/refute lifecycle) |
| — | Keyed read-back `(task_id, revision, error_class)` via Masora's read surfaces only | §5, §3 (never SQLite outside masora) |
| — | Write/read symmetry | §3 (same fold, same index; pending surfaced) |
| R1 | Append-only discipline | unchanged (FORMAT.md §1); restated §1, §4 |
| R2 | Human-gated selective writes | unchanged; restated §1 |
| R3 | Full provenance, never forge `source: human` | §2 (unified provenance alongside `origin`) |
| R4 | No invented anchors; unanchored until cppgraph resolves | §1, §2 (`layer: 2` + `unanchored` allowed), §8 (W-LAYER2-UNANCHORED) |
| R5 | FORMAT-vocabulary only; new fields negotiated here first | this document |
| R6 | No self-managed lifecycle (no gc/tombstones by redwood) | unchanged (docs/REDWOOD_INTEGRATION.md) |
| R7 | Read-back symmetry through the same contract | §3, §5 |
| R8 | Reads only through Masora's surfaces | §5 |
| R9 | Statuses are evidence labels | §3 (the marking never overrides them) |
| R10 | Fail-closed reads | unchanged (read surfaces' behavior); §5 (`E-KEYED-LAYER`) |
| R11 | This document is the contract of record | this document |
| R12 | `logv2` ids are redwood-native content; no executable references | §2 (`reprocase` indexed, never resolved), §3 |
