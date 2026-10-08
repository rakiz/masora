# DESIGN — Closing the verification loop: structural replay, `recheck`/`history`, `same-as`

Status: PROPOSED (2026-10-08; revised after two independent design reviews,
same day). Owner decision: the "deferred until ×10 base scale" block of
TODO.md Phase 6 is un-deferred. This doc covers the three un-deferred work
items as one coherent theme — **the verification loop closes**: proofs are
actually executed (replay), re-verification is a first-class guided flow
(`recheck`) with an exhaustive audit surface (`history`), and duplicate
lineages can be collapsed without violating append-only (`same-as`).

Grounding: FORMAT.md §4 (proof_query fields, replay-outcome rules),
MASORA_DESIGN.md §5.2 (proof query format), §6.2 (resolution/sel — the
resolution enum is CLOSED: `current|stale|restored|none` + unknown shadow),
§11 (`replay(query) → result` provider sketch), §12 item 6 (`same-as`
postponed), SPEC.md:15-16/20/25/46-48, docs/TROUBLESHOOTING.md `W-REPLAY`
row, docs/CPPGRAPH_INTEGRATION.md (facts contract versioning),
`masora/diagnostics.py`, `masora/checker.py:133` (today's W-REPLAY),
`masora/mcp.py:496-521` (today's honest two-step in `_tool_verify`),
`masora/providers.py` (existing `CppgraphRegistry`/`GraphHandle`),
`masora/index.py:42` (index SCHEMA_VERSION), `masora/compact.py` (witness
selection), and the fold oracle `tests/test_fold_bruteforce.py`.

---

## 1. Scope

Three items, one theme:

1. **Structural-proof replay** — execute the `proof_query` stored on a
   `class: structural` claim and compare the result to `expect` (set-equality
   over symbol strings). Replay runs (a) at verification time — the `verify`
   MCP tool refuses to mark a structural claim verified when replay
   definitively fails — and (b) in `masora check` via a separate,
   provider-pluggable replay pass (cppgraph in v1).
2. **`history` and `recheck` MCP tools** (plus a thin CLI surface for
   `history`) — `history` prints the full event chain of one lineage;
   `recheck` re-collects fresh evidence against the current checkout + graph
   and appends a new verify/doubt event.
3. **`same-as` duplicate-lineage handling** — mark two lineages as duplicates
   so ONE survives as canonical and the other resolves to a pointer, never
   deleted (append-only preserved), with defined effects on resolution, sel,
   search, facts, check, compact and gc.

### Non-goals (explicitly out of scope)

- Per-branch context stamping beyond what `recorded_at.lines` already does
  (nothing new).
- Non-code anchors (`file`, `url` providers) — anchors stay `code` only in v1;
  proof queries target cppgraph symbol queries only in v1 (SPEC.md:20, :47).
- CI pipeline wiring — publication stays PR-based, one branch/one PR per sync,
  `masora check` local (SPEC.md:25).
- Bulk re-verification: replay is never run "in bulk at reindex" for status
  computation (MASORA_DESIGN §5.2); the check-side replay pass runs one query
  per structural claim, on demand, CLI-invoked only.
- Persistent replay-outcome state: a replay mismatch is a WARNING in v1, never
  a stored suspect flag (see §2.3, sub-section (b)) — a persistent
  suspect-from-replay channel is the explicitly deferred follow-up.
- Merging content across lineages: `same-as` in v1 is a pointer, not a merge
  of events; no lineage rewriting, no ULID re-parenting.
- Embeddings, co-change mining (unchanged deferrals).

---

## 2. Item 1 — Structural-proof replay

### 2.1 What exists today

- `proof_query = {tool, args, expect, provider_version}` is already
  schema-validated at write and check time (FORMAT.md §4: `tool` is
  `<provider>.<query>` with only the `cppgraph.*` prefix registered; `args` a
  non-empty mapping; `expect` a structured mapping `{op, value}` with
  `set-equality | count | superset`; free-text expects rejected via
  `E-PROOFQUERY`). `check` only validates shape today.
- `masora check` standalone emits `W-REPLAY` ("proof replay not wired in
  standalone check", `checker.py:133`) and sets `proof_replay: "unknown"` in
  its summary (`checker.py:481`).
- `_tool_verify` (`mcp.py:496-521`) appends the honest "proof not replayed"
  evidence line on a structural target and never executes the query.
- `masora/providers.py` already opens the cppgraph graph store
  (`CppgraphRegistry`, `GraphHandle`, `discover_graph_db`) and serves
  `fingerprints` / `edges`; it refuses a graph behind HEAD at write time.

### 2.2 Options considered

- **A. Replay inside the index build** (every `masora index` runs all stored
  queries and stores outcomes in SQLite). Rejected: violates lazy verification
  (SPEC.md:19 — never bulk at reindex), makes index content non-deterministic
  w.r.t. provider availability, and the index is disposable — an outcome that
  only lives there is recomputed on every rebuild anyway.
- **B. Replay inside `check_base` itself** (the whole-tree validation runs
  queries as it validates). Rejected: `check_base` is shared by
  `write_and_check`, `sync`, `gc`, `compact` and `build_index` and MUST stay
  provider-free — its results are part of the deterministic-rebuild guarantee
  (SPEC.md:46: same repo state + probe budget ⇒ same resolution), and
  provider availability is not a function of the base state. Replay in check
  must be a separate, explicitly-invoked pass.
- **C. Replay at verification time + a separate CLI replay pass in check**
  (chosen). The verifier is forced to run the proof before claiming
  `verified`; `masora check` re-runs stored proofs in an opt-in pass with a
  provider, degrading to the existing warning when the pass is not run.
  Matches MASORA_DESIGN §5.2 ("replay happens when a verification is recorded
  or re-checked") and §11 (`replay(query) → result`), keeps the index
  passive, keeps cppgraph optional.

### 2.3 Chosen design

**proof_query shape (v1, normative):**

```
tool:   "cppgraph.<query>"   — v1 registers exactly these queries, named after
        cppgraph's REAL read-only surface:
        cppgraph.who_calls      — args: {symbol: "<scip string>"}
        cppgraph.what_it_calls  — args: {symbol: "<scip string>"}
        (the registered prefix stays "cppgraph.*", checked by prefix)
args:   mapping, per-query schema above; all values strings; non-empty.
expect: {op: "set-equality" | "count" | "superset",
         value: ["<scip string>", …] | <int>}
provider_version: "<quoted string>"  — recorded for provenance; checked for
        well-formedness only (unchanged).
```

- Query kinds: **`who_calls` and `what_it_calls` only** (review N4 — the
  earlier `explain` entry was not a real tool name; cppgraph's tool is
  `explain_symbol`, and a name-lookup kind like `find` is capped and can be
  ambiguous above the resolve cap, so it is dropped too). Both kinds are
  deterministic set-valued queries for a single symbol — no probe budget
  involvement, no stable-expectation problem.
- **The adapter reads the graph store DIRECTLY, not through the MCP tools'**
  caps/limits/defaults: results are **uncapped** (no 40-hit default limit) and
  **include test callers** (no exclude_tests filtering) — the recorded proof
  must replay against the same edge universe the fingerprints hash (sorted
  callee SCIP strings from `calls` edges only, caller side symmetric).
  **Normalization is normative per query:** `who_calls` → the **set of caller
  SCIP strings** (exact, canonical uppercase SCIP identity strings);
  `what_it_calls` → the **set of callee SCIP strings**. Sets, not lists —
  duplicates collapse, order never matters. Comparison semantics:
  `set-equality` — normalized result set equals `expect.value` exactly;
  `count` — `len(result) == value`; `superset` — `expect.value ⊆ result`
  (`count` and `superset` are already accepted by FORMAT §4; v1 replay
  implements all three, all over symbol strings).
- **`unsupported` tools** (review N3): a `proof_query.tool` whose prefix is
  registered but whose query is not implemented by the provider (e.g. legacy
  `cppgraph.calls` stored before this whitelist was fixed — FORMAT.md:231's
  own example) reports `unsupported` and **flows through the honest two-step,
  never a refusal**: check → `W-REPLAY` (outcome `unknown`); `verify`/
  `recheck` → the existing "proof not replayed" evidence line. Existing
  stored `cppgraph.calls` proof_queries keep flowing through the two-step
  until replay support (if any) is added for them.

**Provider interface (pluggable, code-only in v1):**

```python
class ReplayProvider(Protocol):
    def available(self) -> bool: ...          # graph store found, at HEAD
    def graph_commit(self) -> str | None: ...
    def replay(self, tool: str, args: dict) -> ReplayResult:
        ...   # ReplayResult = outcome ("match" | "mismatch" | "not_found"
              #        | "unavailable" | "unsupported") + normalized result set
```

Implemented in `masora/providers.py` next to `CppgraphRegistry` (a `replay`
method on the registry; the `Protocol` is the seam a future non-cppgraph
provider implements). Registry opening reuses the existing
`discover_graph_db` / behind-HEAD refusal, so replay inherits the same
freshness discipline as fingerprints. **cppgraph stays optional
(SPEC.md:20):** no graph store → `available() == False` → the two behaviors
below degrade exactly as specified.

**(a) At verification time — `verify` MCP tool (breaking change to today's
behavior):**

- Structural target + provider available → the tool runs the replay before
  writing. `match` → the verify proceeds; its `evidence` records the replay
  line `replay <tool> <graph_commit>: match (N symbols)` and the
  `proof not replayed` line is no longer appended.
- **Definitive failure — `mismatch` or `not_found` → hard refuse:** no event
  is written (atomicity, FORMAT §6), `isError` result carrying the new
  `E-MCP-REPLAY` diagnostic with the diff (expected vs got). Rationale
  (*settled by design review*): recording `verified` on a proof that just
  failed is a lie on the event itself; append-only cannot take it back. The
  claim itself is untouched — a failed replay invalidates the VERIFICATION,
  not silently the claim (MASORA_DESIGN §5.2); the correction paths are a new
  claim version (code moved) or a refute (the claim was wrong).
- **Provider unavailable OR tool `unsupported` → the honest two-step KEPT**
  (review refinement): the verify proceeds and carries the existing explicit
  "proof not replayed" evidence line, as today. `unavailable` is
  near-unreachable (the fingerprint collection just before it already needs
  the graph and refuses via `E-MCP-GRAPH`), and the two-step is the honest
  record when it does happen. Refusing on *definitive* evidence and degrading
  on *absent/unsupported* evidence is the consistent split.
- Semantic targets: unchanged — no replay, no refusal.
- CLI: there is no CLI write command today (E-MCP-HUMAN note); none is added.

**(b) In `masora check` — a SEPARATE replay pass, CLI-only, provider-pluggable,
WARNING-ONLY (review N2):**

- **`check_base` stays pure.** The shared whole-tree validation
  (`checker.check_base`, used by `write_and_check`, `sync`, `gc`, `compact`,
  `build_index`) performs NO provider work and its behavior is unchanged —
  replay outcomes are never event validity (FORMAT §4), so this is honest:
  nothing in check_base could consume a replay result without breaking
  rebuild determinism (SPEC.md:46).
- New CLI parameters on `masora check`: `--repo <path>` (the code checkout
  whose graph store replays the proofs; required with `--replay`),
  `--replay` (force on; error if no provider is discoverable) and
  `--no-replay` (explicit off). When a repo is given and a graph store is
  discovered, replay defaults ON (review Q settled — mirrors how fingerprints
  are already served when present); the pass runs AFTER `check_base` completes
  with zero errors (replay only meaningfully audits a valid tree), iterates
  the parsed structural claims — ONE proof per lineage, the newest ACTIVE
  structural version (older active versions and refuted ones are NOT replayed:
  history carries no live verification) — and reports per-claim outcomes:
  - `match` → `proof_replay: "match"` in the check summary; no diagnostic.
  - `mismatch` → **new warning `W-REPLAY-MISMATCH`** naming the lineage, the
    tool and the diff, and `proof_replay: "mismatch"` in the summary. **Warning ONLY** — there is NO suspect persistence in
    v1: `check` is stateless and, with option A (storing outcomes in the
    index) rejected, no durable state can carry a replay outcome. Statuses
    stay exactly as authored; the warning tells the READER that the recorded
    proof no longer replays. A persistent channel (an index-side `suspect`
    flag computed from replay outcomes) is the explicitly deferred follow-up
    (see §6).
  - `unavailable` (store present but unreadable mid-run, or behind HEAD) →
    `W-REPLAY` with outcome `unknown` — never a silent pass.
  - `unsupported` → `W-REPLAY` with outcome `unknown` (the two-step).
- **`sync` does NOT replay**: publication validation stays provider-free and
  fast; the replay pass is a local audit an author runs explicitly. The
  W-REPLAY row's "sync runs the diff, check validates" division is unchanged.
- Standalone check without `--repo`/provider: the pass is skipped and
  `W-REPLAY` fires as today. The warning's semantics NARROW: it now fires
  only when the replay pass did not run or could not evaluate a claim —
  never when a graph was present and the query evaluated.

**Diagnostic codes (two-way sync, `tests/test_docs.py`):**

| Code | Where | Meaning |
|---|---|---|
| `E-MCP-REPLAY` *mcp* | new | `verify` on a structural target refused: definitive replay mismatch or not_found (nothing written) |
| `W-REPLAY-MISMATCH` *check-replay* | new | replayed proof_query does not set-equal `expect` — WARNING ONLY, no persisted status change; the reader is told the recorded proof no longer replays |
| `W-REPLAY` | re-scoped | fires when the check-side replay pass did not run or could not evaluate (no provider, unreadable store, unsupported tool); message updated accordingly |

**Contract changes:** FORMAT.md §4 replay-rules paragraph (already written
ahead of this work — verify refusal at write path is an MCP-tool rule, not a
new event-validity rule, so FORMAT §7 stays untouched); FORMAT §5.2 honest
two-step paragraph gains "…unless the provider replayed the proof at
verification time, in which case evidence records the replay line instead
(provider unavailable, or the recorded tool unsupported, keeps the two-step)";
the FORMAT §5.1 comment and §5.2/§5.4 evidence EXAMPLES change
`cppgraph.calls` → real tool names; FORMAT.md:104 evidence parenthetical and
FORMAT.md:100 `reason` row are re-checked when the same-as kind lands (see
item 3); SPEC.md:15-16 and :47-48 move from "in v1 that proof is NOT
replayed" to the new behavior; docs/ARCHITECTURE.md — its "standalone check
does no anchor resolution" claim is updated to describe the separate opt-in
replay pass and the provider-free `check_base` invariant; MASORA_DESIGN.md
§12.16q (the honest two-step note) marked superseded-at-verify-time with a
pointer here; docs/TROUBLESHOOTING.md — `W-REPLAY` row re-scoped (with
Wave 2) and the `E-MCP-REPLAY` / `W-REPLAY-MISMATCH` rows added (with their
waves).

**Tests:** unit tests for the two query normalizers (uncapped, test callers
included) against a fixture graph store; `_tool_verify` paths (definitive
mismatch / not_found → refusal with atomicity asserted; unavailable /
unsupported → two-step evidence line; match → replay evidence line);
replay-pass tests (on/off, after-check ordering, no-provider error with
`--replay`, `W-REPLAY` narrowing, `W-REPLAY-MISMATCH` warning-only rendering,
`unsupported` → `W-REPLAY`, sync never replays); `test_docs.py` two-way sync
picks the new codes up automatically. Fold oracle: untouched — replay adds no
event kind and no fold input.

---

## 3. Item 2 — MCP tools `history` and `recheck`

The MCP surface grows from **9 tools to 11** (`unrefute` already exists;
docs/ARCHITECTURE.md's tool list is updated in the same change).

### 3.1 `history`

The exhaustive cousin of `explain` (which renders the current envelope).
Input/output schema, in the `search`/`explain` style (string-in,
rendered-text-out, `isError` for failures):

```
history(id: string, repo_root: string, base?: string)
  → every event of the lineage, ULID-ordered, one block each:
    kind, id, targets, source (+name/effort), timestamps, reason, evidence,
    activity state (active / refuted-by / inactive-because-target-inactive),
    per-verify: doubted?, refuted?; folded status line (displayed version,
    resolution, verification) as the footer.
```

- Target may be a lineage ULID or any event ULID of the lineage (resolved via
  the existing `_resolve_target`-style lookup; unknown id → the new
  **`E-HISTORY-UNKNOWN`**, matching the `E-EXPLAIN-UNKNOWN` precedent — a
  tool-specific unknown-target code, not a reuse of `E-MCP-UNKNOWN-ID`, which
  means something narrower on the write tools).
- Read-only; uses the existing `checked(base_dir)` full-base pass; no provider
  needed (activity comes from the fold, not from fingerprints); renders anchor
  outcomes only when a `repo_root`/graph is cheaply available — absence is
  rendered "anchors: not evaluated", never guessed.
- New diagnostics: `E-HISTORY-UNKNOWN` (+ TROUBLESHOOTING row, same change).
  Reuses `E-MCP-NO-BASE`, `E-MCP-ARGS`.

### 3.2 `recheck`

Guided re-verification of ONE claim version against the CURRENT checkout +
graph; the tool runs/collects the evidence and appends the resulting event —
the agent supplies the interpretation, the tool supplies the mechanics.

```
recheck(id: string,            # a claim version ULID (or lineage → displayed version)
        repo_root: string,
        base?: string,
        verdict: "verify" | "doubt",
        reason: string,        # mandatory for doubt; for verify becomes extra evidence context
        evidence?: string[],   # additional human/agent evidence lines to record
        source: "llm", name?, effort?)     # same provenance rules as verify/doubt
```

Behavior:

1. Resolve target (as `verify` does); refuse human source (`E-MCP-HUMAN`,
   unchanged rule).
2. Collect fresh evidence mechanically:
   - anchor fingerprints vs the claim's immutable set (drift → report; per
     FORMAT §7.7 the write path refuses a verify against changed fingerprints
     with `E-MCP-DRIFT` — recheck surfaces the drift and stops, telling the
     agent to write a new claim version);
   - suspect recomputation from fresh neighbour snapshots;
   - **structural target → replay the recorded `proof_query` first** (item 1
     machinery): `match` → verdict `verify` allowed; definitive
     `mismatch`/`not_found` → the tool REFUSES the `verify` verdict
     (`E-MCP-REPLAY`) and reports the diff — the agent's correct move is then
     `doubt` on the existing verify or a refute; **provider unavailable or
     tool `unsupported` → BOTH verdicts go through** exactly like `verify`
     (the honest "proof not replayed" evidence line is appended; never a
     refusal — §2.3's rule) — refusing the verify on definitive evidence
     alone is what protects the meaning of `verified`; a doubt is the
     cautious direction and always honest.
   - semantic target → no replay; fingerprint + suspect evidence only.
3. Append ONE event: `verdict: verify` → a fresh `.verify` (with fresh
   `snapshots`, `verified_at.commit/graph_commit`, evidence = mechanical
   replay/suspect lines + the agent's `evidence`); `verdict: doubt` → a fresh
   `.doubt` targeting the displayed version's newest active verify (mandatory
   `reason`).
4. Recheck never modifies anything; it is sugar over `verify`/`doubt` with the
   mechanical evidence collected — the same write path (`write_and_check`),
   the same atomicity.

Relation to replay in one line: **`recheck` on a structural claim = replay +
append**; `recheck` on a semantic claim is `verify`/`doubt` with fresh
fingerprints pre-collected.

**CLI surface:** `masora history <base-dir> <lineage>` is a thin wrapper over
the same renderer as the tool (like `masora explain` today). `recheck` was
planned MCP-only in v1, but ships a thin CLI wrapper too (decision
2026-10-08, mirroring `history`'s precedent — one implementation, the CLI
delegates to `_tool_recheck`, never a parallel writer); it remains an agent
flow — a human does the same by running `masora check` + reading `history`.

**Tests:** `history` rendering over a fixture lineage with verify → doubt →
undoubt → refute → unrefute chains (activity labels match the fold oracle's
activity computation); `E-HISTORY-UNKNOWN` on a bad id; `recheck` verdict
paths (structural match → verify written with replay evidence; definitive
mismatch → verify refused, nothing written; unavailable/unsupported → both
verdicts proceed via the two-step, never refused; doubt targets the right
verify; drift → E-MCP-DRIFT).

---

## 4. Item 3 — `same-as` duplicate-lineage handling

Problem (MASORA_DESIGN §7 "known future problem", §12 item 6): two writers
independently created two lineages for the same knowledge. ULIDs make the
future event purely additive; nothing may be deleted.

### 4.1 Options considered

- **A. Index-only merge flag** (a config/annotation outside the .md corpus
  says lineage X is a duplicate of Y). Rejected: it is durable state outside
  git's .md contract — violates "Git is the single durable store" (SPEC.md:46)
  and would not propagate across clones.
- **B. Reuse refute + pointer** (refute the duplicate's versions, `reason`
  names the canonical lineage). Rejected: a refute means "this is FALSE" — a
  duplicate is not false, and the negative envelope would announce
  `NOT: <summary> — refuted` for knowledge that is actually correct
  elsewhere. Wrong semantics, misleading injection.
- **C. New event kind `.same-as`, living in the duplicate lineage, pointing at
  the canonical lineage** (chosen). Additive (FORMAT §1 lists the kind; ULIDs
  make it safe — §12 item 6's own prediction), reversible via the existing
  refute-of-any-event rule, and it reuses the fold's active-event machinery
  instead of inventing a second precedence system.

### 4.2 Chosen design

**New event kind `same-as`** (file `<ULID>.same-as.md`):

```yaml
format_version: 1
id: "01JD…"                    # new ULID, unique base-wide
lineage: "01JB…"               # the DUPLICATE lineage (this event lives there)
kind: same-as
targets: "01JB…"               # THIS lineage's founder (same-lineage rule kept, §7.6)
canonical: "01J8…"             # quoted ULID of the CANONICAL lineage's founder
source: human|llm
name / effort                  # provenance, as every event
recorded_at: {commit, graph_commit, lines?}
reason: "Duplicate of 01J8…: same anchors, same statement; keep 01J8…"
evidence:                      # optional, like .doubt
  - "anchor overlap: 2 shared identities; statements differ only in wording"
cost_tokens: 12000             # optional, economics only (shared rule)
```

**Field sets (definitive, review M7 — clean):**

- **Required:** `format_version`, `id`, `lineage`, `kind`, `targets` (THIS
  lineage's founder claim), `canonical`, `source`, `recorded_at`, `reason`.
- **Optional:** `name`, `effort` (iff `source: llm`), `evidence` (same
  optional status as on `.doubt` — a pointer to the duplicate detection that
  motivated the event), `cost_tokens` (economics only, the shared rule).
- **Forbidden:** `verified_at`, `snapshots`, `anchors`, `statement`,
  `summary`, `class`, `unanchored`, `unanchored_reason`, `contradicts`,
  `proof_query`, `questions`, `keywords`.

Key decisions:

- **The event lives in the duplicate's lineage and targets that lineage's
  founder.** This preserves FORMAT §7.6's `event.lineage == target.lineage`
  rule for `targets` unchanged. **`canonical` is the FIRST cross-lineage
  reference in the format** — unlike `contradicts` (which FORMAT §7.8 pins to
  same-lineage claim versions), it resolves in another lineage by design, so
  it gets its own validation rules below and its own liveness semantics
  (gc, next bullet).
- **`canonical` resolution (review N5/N10 — three distinguishable cases,
  evaluated over ACTIVE `same-as` events only; a REFUTED `same-as` event is
  ignored by all three — at most a W-SAME-AS-DUP-style warning — so the
  refute-then-gc escape path below passes check):**
  1. **Field absent or resolves to a non-founder or into the same lineage**
     → hard error **`E-SAME-AS`** (fail-closed).
  2. **The canonical ULID resolves to a TOMBSTONED lineage (the ULID is
     present in `deleted.toml`)** → hard error **`E-SAME-AS`** — mirrors
     §7.10's merged-tree re-validation discipline for targets: a tombstoned
     target can never return, so the alias can never activate; failing closed
     at check time (attributed to the same-as file's path, like any resolved
     mismatch) is the honest refusal, not a permanently-dead warning.
  3. **`canonical` well-formed but merely absent** (founder not yet merged —
     cross-PR) → tolerated with a dangling warning (consistent with §7.5):
     the alias stays **INACTIVE** — the fold falls back to the duplicate
     lineage's OWN normal resolution, and the lineage is flagged `suspect`
     (the dedup cannot be honored; surfacing the duplicate as plain knowledge
     would be wrong, surfacing nothing would be silent data loss). Never a
     silently-null display. When the canonical lineage arrives in a later
     PR, check passes and the alias activates.
- **`canonical` and gc liveness:** FORMAT §7.10's liveness rule ("references
  that keep a lineage alive are `targets`, `lineage` and `contradicts`") is
  AMENDED to add `canonical`: an actively-aliased-to lineage cannot be
  silently gc'd out from under its aliases. **`masora gc` REFUSES to collect
  a lineage that is the `canonical` target of any ACTIVE `same-as` event**
  (`E-GC-CANONICAL`, fail-closed), listing the aliasing lineages — **unless
  every aliasing lineage is part of the SAME gc invocation** (review N6:
  batch cleanup of a duplicate cluster is legitimate; the refusal fires only
  when a surviving lineage would dangle). The refuse-vs-warn choice: refusing
  is fail-closed; auto-inactivating the aliases would be a silent semantic
  mutation of events gc did not touch. The human who really wants to delete
  the canonical lineage refutes the `same-as` events (in the same gc batch,
  or first) — append-only all the way down. **Refute interaction with §7.10:**
  a refute of a `same-as` event is an ordinary new event in the aliased
  lineage; the gc invocation that deletes the canonical lineage and the
  refutes that deactivate its aliases ship in the SAME branch/PR, and §7.10's
  merged-tree re-validation sees the refuted state (alias inactive,
  `canonical` no longer a liveness reference) — consistent by construction.
  Tombstoning an ALIASED lineage itself stays permitted: its events go, the
  surviving `same-as` events in OTHER lineages are unaffected (they point the
  other way); the gc'd lineage's own dangling references warn as usual.
- **No chains, no mutual alias (review N9 — lineage-level check, not
  event-level):** an EVENT-level cycle check cannot see mutual aliasing —
  founders have no outgoing edges, so A's same-as and B's same-as never
  appear as a target cycle. Therefore there is **no `E-SAME-AS-CYCLE`**;
  instead **`E-SAME-AS-CHAIN`** is defined over a LINEAGE-LEVEL graph:
  node = lineage, edge = lineage → the lineage of its newest active
  `same-as`'s `canonical`. The check runs **AFTER the fold, activity-aware**:
  only ACTIVE `same-as` events produce edges, so a refute of one side
  repairs an append-only tree (the fixed point converges on the active set,
  same argument as FORMAT §6's activity evaluation), and the check rejects
  any lineage whose active canonical chain has length > 1 (one hop only —
  no transitive alias resolution to design or explain). **Ordering is
  normative:** activity resolution → fold (alias computation) → lineage-level
  chain check ON THE FOLDED STATE. A↔B (each actively aliasing the other) is
  caught as a chain of length 2 on both sides → `E-SAME-AS-CHAIN`, reported
  by check before any consumer (search/facts/envelopes) renders aliased
  output.
- **Reversibility:** the existing rule "refute may target any event ULID"
  already covers it — an active refute of the `same-as` event makes it
  inactive, the duplicate lineage returns to normal resolution. No new
  reverse kind.
- **Uniqueness (a selection rule, review m7):** at most ONE active `same-as`
  per duplicate lineage is meaningful; when several exist (a concurrent-writer
  duplicate of the dedup itself), it is a warning (`W-SAME-AS-DUP`) and the
  **newest by ULID wins**. This "newest wins" choice is NOT inside
  `resolve_activity` (the activity fixed point stays untouched — same-as
  events are ordinary refutable events there); it lives in the fold's
  alias step: `fold_lineage` picks the newest active `same-as` of the
  lineage (after activity resolution) and hands its `canonical` to the
  alias computation — the same place `sel` picks the displayed version, so
  it is deterministic and oracle-checkable.

**Effects (defined precisely):**

- **Fold / resolution:** `same-as` participates in the activity fixed point
  as an ordinary refutable event (nothing changes in `resolve_activity`).
  When an active `same-as` exists (and `canonical` resolves — see case 3
  above), the duplicate lineage's fold resolves with **`resolution: "none"`
  plus `LineageFold.alias_of` set to the canonical LINEAGE ULID** (review N1:
  `alias_of` is NOT a boolean flag — it is a NULLABLE canonical-lineage ULID
  on the fold: `None` for every normal lineage, the canonical lineage's ULID
  when aliased). The resolution enum stays CLOSED
  (`current|stale|restored|none` + unknown shadow) and is NOT amended;
  `displayed: null`, versions excluded from sel entirely (never candidates,
  never restore candidates), and the lineage is flagged `suspect` when the
  alias is inactive due to a dangling canonical. Knowledge displays from the
  canonical lineage.
- **Envelopes / facts injection (facts contract v4, review N1):** an aliased
  lineage injects NOTHING as knowledge and nothing as negative knowledge —
  it BYPASSES the effective-version fallback entirely (no summary injection
  from any version). When the anchor matches an aliased lineage, the facts
  output contains ONE pointer envelope rendered as
  `SAME-AS: <summary> — duplicate of lineage <canonical>` (the summary being
  the founder's, for readability only — never knowledge injection), followed
  by the canonical lineage's own envelope if it matches. **Facts v4 JSON
  shape (explicit):** every fact object gains a nullable **`alias_of`** field
  — `null` on every normal fact; on a pointer envelope it carries the
  canonical LINEAGE ULID and the envelope carries `resolution: "none"`, no
  `statement`/`anchors` payload (pointer-only). Per the
  docs/CPPGRAPH_INTEGRATION.md any-field-addition rule this is a MAJOR
  **CONTRACT_VERSION bump → v4** (`masora/facts.py`); `_FLAG_NAMES` handling
  is updated accordingly (the alias is carried as the `alias_of` FIELD, not a
  boolean flag). **Softened cost (review N8):** the v4 output is emitted ONLY
  when the base contains an active alias — bases without aliases keep
  emitting v3 unchanged, so the everyday reader never needs the upgrade.
  **Dual-version window caveat:** the facts docs today do not define a
  reader that consumes two contract versions, so **Wave 5 is coupled to a
  cppgraph release that understands v4** (a prerequisite, not an afterthought
  — see §5).
- **search:** aliased lineages are excluded from FTS hits by default
  (`search` reports them only in the "N more matched, deduplicated" omitted
  count); `masora explain` on an aliased lineage prints the pointer and still
  renders the full chain (history stays readable — the events are not gone).
- **Index (review N1):** the SQLite index gains a **`lineages.alias_of`
  column** (NULL, or the canonical lineage ULID) and its **SCHEMA_VERSION
  bumps** (`masora/index.py:42`) — the index is disposable and always rebuilt
  from scratch, so the bump costs nothing beyond the rebuild.
- **check:** schema row for the new kind (below); `canonical` resolution per
  the three cases (absent/non-founder/same-lineage → `E-SAME-AS`;
  tombstoned → `E-SAME-AS`; absent-not-tombstoned → dangling warning);
  lineage-level chain check (`E-SAME-AS-CHAIN`, activity-aware, after the
  fold); one-active/newest-wins warning; aliased lineages keep passing all
  existing rules (their events stay valid).
- **compact (normative, reviews M6 + N7):** `masora compact` **skips aliased
  lineages at the PLAN level, for BOTH tombstoning (`deleted_events`) and
  `--rehome`** — no witness selection, no event removal, every version kept;
  skipped lineages are named in compact's output ("N lineages skipped:
  aliased"). To keep the fail-closed proofs valid regardless of plan
  regressions: **`observable_state` and `_status_tuple` gain `alias_of`** (a
  lineage whose alias state changed diverges, `E-COMPACT-DIVERGE`, rather
  than silently compacting under a changed identity), and **`select_witness`
  marks every `same-as` event AND every refute targeting a `same-as` event as
  must-keep** — so even a hypothetical witness over the lineage could not
  drop the dedup or the escape hatch. Chosen because compact's fail-closed
  proof (`E-COMPACT-DIVERGE`) is "the witness fold equals the full fold of
  the lineage"; over an aliased lineage the full fold carries `alias_of` and
  a version-event witness could not reproduce it. **Divergence test:** a
  fixture where an aliased lineage's observable_state is compared with and
  without `alias_of` in the tuple — must diverge (fail closed), proving the
  state tuple actually covers the alias.
- **gc:** as above — refuse on actively-canonical lineages
  (`E-GC-CANONICAL`) unless every aliasing lineage is in the same invocation;
  permit on aliased ones.

**Fold-oracle impact (mandatory):** `same-as` changes what
`fold_lineage`/`LineageFold` produce, so the oracle coverage extends in
`tests/test_fold_bruteforce.py`: brute-force graphs gain a `same-as` event
kind (refutable by `refute`), with the **single-lineage local properties**
"an active same-as (with a resolvable canonical stub) makes every version
non-candidate, resolution `none`, `alias_of` set to the canonical stub" and
"refuting the same-as restores exactly the pre-same-as fold" checked against
the brute-force oracle exactly like the refute/undoubt properties today. The
oracle proves the LOCAL fold property per lineage; the cross-lineage
interaction (alias activation when the canonical lineage exists vs dangling
when it does not, vs tombstoned-fails) is NOT an oracle property — it is
covered by dedicated cross-lineage fixture tests (two-lineage base: alias
active / dangling / tombstoned-canonical error / gc-refusal /
refute-restores, review m1). The existing fold rule proofs stay intact; this
ADDS coverage.

**Contract changes:** FORMAT.md — §1 kind list + `.same-as` suffix, §4 kind
enum + `canonical` field row (quoted ULID, same-as only, CROSS-lineage by
design), §4 fields-per-kind row for `same-as` (per the definitive sets
above), §5 template §5.5, §6 fold paragraph (aliased lineages: `none` +
`alias_of` ULID, dangling ⇒ inactive + suspect, tombstoned ⇒ error), §7.10
liveness text amended to add `canonical` + the gc batch exception.
SPEC.md — remove "Duplicate-lineage merging via a `same-as` event: postponed"
from Out of scope; envelope line gains the alias-of semantics.
MASORA_DESIGN.md §12 item 6 — un-postponed with a pointer here; §6.2's
resolution-enum text gains the `alias_of`-on-the-fold note (enum unchanged).
docs/ARCHITECTURE.md — tool count and the same-as pass-through.
docs/CPPGRAPH_INTEGRATION.md — facts CONTRACT_VERSION v4 (alias-conditional
emission) + pointer envelope + `alias_of` field. docs/TROUBLESHOOTING.md —
rows for the new codes.

**New diagnostics:**

| Code | Where | Meaning |
|---|---|---|
| `E-SAME-AS` | check | `canonical` field absent, resolves to a non-founder, points into the same lineage, or resolves to a TOMBSTONED ULID (`deleted.toml`) — fail-closed |
| `E-SAME-AS-CHAIN` | check | lineage-level alias chain (A→B or A↔B): the lineage's active `canonical` points to a lineage that is itself actively aliased; checked activity-aware AFTER the fold |
| `E-GC-CANONICAL` *gc* | gc | refusing to gc a lineage that is the `canonical` target of an active `same-as` outside the same gc invocation; refute the alias events (same batch or first) |
| `W-SAME-AS-DUP` | check | more than one active `same-as` event in one lineage; newest by ULID wins |

**Tests:** schema round-trip (canonical form, quoted ULID); check cases
(same lineage, absent field, tombstoned canonical → error; absent-not-
tombstoned → dangling warning + inactive alias + suspect; chain; mutual
A↔B → chain error; refute-repairs-chain); fold behavior incl. the oracle
extension and the cross-lineage fixture tests; envelope/search/facts alias
rendering incl. facts v4 shape (`alias_of` nullable per fact, v3 emission
when no alias) and the index `lineages.alias_of` column + SCHEMA_VERSION;
refute-the-same-as restore path; compact plan-level skip (tombstone +
`--rehome`) + the divergence test; gc interplay (tombstoned aliased lineage
permitted; canonical refused; same-invocation batch accepted).

---

## 5. Implementation plan (waves, each ending green: pytest + ruff)

Order justification: replay is the foundation both `recheck` (uses it) and the
verify-refusal semantics (changes the evidence text `history`/`recheck`
render) depend on; `recheck`/`history` follow; `same-as` is independent of
both and lands last because it touches the fold, the facts contract, the
index schema and the gc liveness rule (highest blast radius, its own wave,
its own oracle extension).

1. **Wave 1 — replay provider + MCP verify integration.**
   a. `ReplayResult` + `replay(tool, args)` on `CppgraphRegistry`; the two
      query normalizers (`who_calls` / `what_it_calls`: direct graph-store
      reads, uncapped, test callers included; unit tests against a fixture
      graph).
   b. `E-MCP-REPLAY` in `diagnostics.py` + TROUBLESHOOTING row (same change).
   c. `_tool_verify`: replay-before-write for structural targets; definitive
      mismatch/not_found → refuse; unavailable/`unsupported` → honest
      two-step kept; match → replay evidence line. Update the MCP tool
      description + `tests/test_mcp.py`.
   d. SPEC.md / FORMAT.md §5.2 / FORMAT example `cppgraph.calls` renames /
      MASORA_DESIGN §12.16q note ship with this wave. (The TROUBLESHOOTING
      `W-REPLAY` row re-scope moves to Wave 2 — it describes the check-side
      pass.)
2. **Wave 2 — check-side replay pass (warning-only mismatch).**
   a. `masora check` gains `--repo`, `--replay`, `--no-replay`; the replay
      pass runs after `check_base` (which stays provider-free); summary
      `proof_replay` gains `"match"`; `W-REPLAY` narrows to provider-
      unavailable/unsupported only; `W-REPLAY-MISMATCH` new — WARNING ONLY,
      no persisted status change (+ both TROUBLESHOOTING row changes in this
      wave).
   b. docs/ARCHITECTURE.md check description updated.
   c. Checker/pass tests with/without provider; sync-never-replays test; docs.
3. **Wave 3 — `history`.**
   a. Renderer extracted from `explain.py` internals; `E-HISTORY-UNKNOWN`
      (+ TROUBLESHOOTING row); `history` tool in `mcp.py` TOOLS +
      `masora history` CLI wrapper; ARCHITECTURE.md tool list; tests.
4. **Wave 4 — `recheck`.**
   a. Evidence collection (fingerprints, suspect, replay) factored out of
      `_tool_verify` so `recheck` reuses it; `recheck` tool + refusal matrix
      (verify refused on definitive mismatch; doubt allowed on
      unavailable/unsupported); tests. (Waves 3–4 both ride wave 1's
      machinery; wave 4 without wave 1 would have to re-decide the structural
      refusal semantics — hence the order.)
5. **Wave 5 — `same-as`.**
   **Prerequisites (review N1/N8):** a cppgraph release whose facts reader
   understands contract **v4** (the dual-version window has no doc support
   today, so the wave is coupled to that release); coordination note in the
   CHANGELOG.
   a. Schema/frontmatter/parser support + `E-SAME-AS`, `E-SAME-AS-CHAIN`,
      `E-GC-CANONICAL`, `W-SAME-AS-DUP` (+ TROUBLESHOOTING rows, same
      change).
   b. Fold: `LineageFold.alias_of: str | None` (canonical-lineage ULID) +
      newest-active-wins selection, oracle extension in
      `tests/test_fold_bruteforce.py`, fold unit tests, cross-lineage fixture
      tests.
   c. Index: `lineages.alias_of` column + `SCHEMA_VERSION` bump
      (`index.py:42`).
   d. Resolution/envelope/search wiring; facts CONTRACT_VERSION v4 (emitted
      only when an active alias exists) + `_FLAG_NAMES` handling + pointer
      envelope; explain/history render the pointer; gc refusal with the
      same-invocation exception; compact plan-level skip + `observable_state`
      / `_status_tuple` / `select_witness` must-keep changes + divergence
      test; FORMAT/SPEC/MASORA_DESIGN §12 item 6/CPPGRAPH_INTEGRATION/
      ARCHITECTURE amendments; docs.

Each wave is independently shippable (1–4 leave `same-as` postponed and
vice-versa; wave 5 additionally requires the cppgraph v4 reader); a wave ends
with the full suite green and the CHANGELOG entry written when the work is
done (dev-workflow).

Rollback: every wave is additive to the event format (no existing event
becomes invalid — `same-as` is a new kind, replay changes tool behavior not
event validity), so rollback is git-revert of the code; no data migration.
The one irreversible-looking change — `verify` now refusing on definitive
replay failure — only affects the not-yet-written events of that session.

**Existing verifies (no backfill, review m10):** append-only means no
existing verify is rewritten and no "proof not replayed" line is
retroactively removed — those events remain the historical facts they were
recorded as, and their authored statuses do not change. What changes from
Wave 2 on is VISIBILITY: the check-side replay pass evaluates the stored
`proof_query` of every structural claim, so an old honest-two-step verify
whose proof no longer replays is reported by `W-REPLAY-MISMATCH` — the
warning tells the reader the recorded proof no longer replays; nothing about
the events themselves moves. A persistent status channel (suspect-from-replay)
is explicitly deferred (§6).

---

## 6. Owner decisions (settled 2026-10-08)

1. **Persistent replay-outcome channel (new, from review N2):** v1 ships the
   mismatch as a warning only; a follow-up MAY add an index-computed
   `suspect`-from-replay flag (the index is the designated home of computed
   status) as its own small change AFTER Wave 5 — the index already
   recomputes everything at rebuild, so a replay pass inside
   `masora index --repo` is the natural mechanism (lazy per-claim, on
   rebuild, never in the .md files). Not scheduled in this doc's waves.
2. **gc on an actively-canonical lineage:** settled in this doc per review
   (refuse `E-GC-CANONICAL` unless every aliasing lineage is in the same
   invocation) — accepted by the owner.
3. **Recheck on a drifted structural claim:** SETTLED by the owner — refuse
   with `E-MCP-DRIFT` and stop; the agent decides doubt vs new version with
   the diff in hand, never an auto-doubt.
4. **`same-as` shape:** SETTLED by the owner — new event kind with a
   `canonical` field (a duplicate is not false; §7.6's same-lineage
   `targets` rule stays intact).
5. **Aliased lineages in search:** SETTLED by the owner — hidden by default
   with an omitted-count note, BUT reachable on explicit demand: an
   `explain`/`history` on the aliased lineage (or a dedicated opt-in flag)
   shows it with its `SAME-AS` pointer — the escape hatch for disputing the
   dedup itself. `explain` and `history` already reach everything; the
   search-side opt-in flag is specified in Wave 5.
6. **`same-as` targeting the duplicate's founder only** — accepted (the
   one-lineage-one-dedup invariant stays trivial).
7. **Check-side replay default:** SETTLED by the owner — replay runs by
   default in `masora check` when a graph is discovered; `--no-replay` opts
   out.
