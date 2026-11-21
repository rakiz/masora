# Architecture

How the code implements the FORMAT.md contract. Section references are to
FORMAT.md unless stated otherwise. Data flow: event files on disk →
canonicalization + schema → cross-file validation + fold → status envelopes
(`check`), or → append-only diff + merged-result validation → one branch and
one PR (`sync`), or → full rebuild of the SQLite index + §6.2 status tuples +
FTS (`index`, searched by `search`).

## Event files and layout (§1)

- A base is a git repo: `YYYY-MM/<slug>-<lineage-ULID>/<ULID>.<kind>.md`
  (the slug is an optional immutable label derived from the founder's summary
  by `write.slugify_summary` — case-boundary split, ≤ 30 chars, `lineage`
  fallback; hand-made trees may use the bare `<lineage-ULID>/` form), plus
  `base.toml` (identity — the one path rule: a root without it is not a base,
  `E-NOT-A-BASE`) and optional `deleted.toml` (tombstone).
- The layout is a collision-avoidance convention only — validation is
  content-based. `checker.py` globs `**/*.md` (skipping `.git`); moving files
  changes nothing. One lineage, one directory: the write path
  (`write.event_relpath`) looks an existing lineage up by ULID suffix and
  joins it; only a founder creates a directory (in its own month).
- Event identity is the ULID (`id` == filename ULID); files are append-only,
  never modified after creation. Whole-lineage deletion is `masora gc`'s job,
  per-event dropping is `masora compact`'s (see the GC and Compact sections
  below).

## Canonicalization and schema (`masora/frontmatter.py`, `masora/schema.py`)

- `frontmatter.py` splits the `---` block and parses it with a custom
  `SafeLoader` that enforces §4 canonicalization at compose time: no
  aliases/anchors (`E-CANON-ALIAS`), no explicit/custom/merge tags
  (`E-CANON-TAG`), no flow style (`E-CANON-FLOW`), no duplicate keys
  (`E-CANON-DUPKEY`), plain scalar keys (`E-CANON-KEY`), quoted values for
  identities/hashes/SHAs/ULIDs and quoted identity keys in `snapshots`/
  `neighbours` (`E-CANON-QUOTE`). `proof_query.args` subtrees are opaque —
  the walk does not look inside them (provider-documented mapping, §4).
- `schema.py` holds per-kind REQUIRED/OPTIONAL/FORBIDDEN field tables and the
  cross-field rules (§4 "Fields per kind", §5): `format_version` must equal 1
  or 2 (`E-VERSION`; version 2 is a layer-2 entry or a `class: decision`
  claim — a v1 decision claim is refused `E-VERSION`, the layer-2 coupling
  pattern), `unanchored`/`anchors`/`proof_query`/`contradicts`/`reason`
  coupling, summary ≤ 120 single-line chars (`E-SUMMARY`), timestamp shape
  `{commit, graph_commit, lines?}` with full 40-hex SHAs (`E-TIMESTAMP`) —
  the optional `lines` fork-point stamp accepting a mapping of line ref →
  40-hex SHA in lexicographic key order, validated structurally only (`check`
  is git-free and never confirms the recorded merge-bases) — anchor and
  snapshot shapes (`E-ANCHOR`), proof-query shape `{tool, args, expect,
  provider_version}` with the `cppgraph.` tool prefix (`E-PROOFQUERY`), and
  the unified provenance rules — `source` (`human`/`llm`/`graph`) on every
  kind, optional `name`, optional `effort` only when `source: llm`
  (`E-PROVENANCE`).
- Every violation raises `CheckFailure` carrying a `Diag` (severity, code,
  message, path) from `diagnostics.py`; parsing never returns a partial
  record. `Diag.render()` is the single output format. On a claim the
  per-field validations run in ONE pass: every field's diagnostics are
  collected in field order and raised together (a writer fixes all bad
  fields with one resubmission); a `CheckFailure` may carry several diags,
  `.diag` being the first — single-diagnostic consumers (one error per file
  in `check` output) are unchanged.

## The fold (`masora/fold.py`, §6)

- **Active event**: not the target of any active refute; a refute is active
  unless targeted by an active unrefute; a doubt unless by an active
  undoubt; dangling events (unresolvable `targets`) are inactive.
- `resolve_activity()` iterates events in **descending lexical ULID order**
  to a fixed point. Backward order is what makes refute-of-refute chains
  resolve (§6 example); on the acyclic reference graph the fixed point is
  unique and order-independent. Non-convergence raises `FoldCycleError` —
  `checker.py` rejects cycles (`E-CYCLE`, topological, clock-free) before
  folding, so the fold only ever runs on the acyclic domain.
- `fold_lineage()` runs **per lineage**: eligible versions are the founder
  (`id == lineage`) and versions whose founder resolves; non-active versions
  are refuted. Every eligible version carries a composed anchor outcome
  (`match`/`mismatch`/`not_found`/`unavailable`, §6.2 step 1 — omitted
  outcomes are the no-provider posture: every version unevaluable) and an
  injected git context (`fold.VersionContext`, unprovable until the
  context-stamping stage injects relations). The two-tier selection `sel`
  (MASORA_DESIGN.md §6.2) picks the displayed version: `sel(active matches)`
  when any match exists, else the fallback `sel(active versions)`. The
  counterfactuals ride the same `sel`: an active `unavailable` version
  shadows (the resolution becomes `unknown`) iff it would win sel over the
  matches, and a refuted version triggers `restored` iff it would win sel —
  only when a match displays. `off_version` is a flag: the fallback's own
  outcome is `not_found` AND its relation is provably `out_of_line`,
  suppressed while the shadow covers the lineage.
  Verification shown = newest active verify targeting `displayed` (the
  `source`s of all active verifies are kept); `doubted` = some active doubt
  targets an active verify of `displayed`.
- Status precedence (MASORA_DESIGN.md §6.2): `none` > `unknown` > `current`/`restored` >
  `stale`. Standalone check has no provider, so any lineage with active
  versions reports `unknown` — never a silent `current`.
- The fold rule is proven by an executable spec: `tests/test_fold_bruteforce.py`
  brute-forces all event-graph DAGs at n ≤ 4 against an independent
  topological oracle, plus sampled n = 5 DAGs, across several evaluation
  orders.

## The checker (`masora/checker.py`)

`check_base()` validates the whole tree in one pass, in this order:

0. **Base gate**: `base.toml` must exist at the passed root (`E-NOT-A-BASE`)
   — a directory that is not a base refuses up front instead of walking the
   tree into confusing stray-file errors; the gate covers every consumer
   (the CLI commands, the write-path pre/post checks, the compact/gc gates).
   The CLI dispatch for `check`/`sync`/`gc`/`compact`/`index`/`search` runs
   one pre-flight base gate before any work: an omitted `base_dir` resolves
   the base in order — the hinted directory itself when it is a base
   (`base.toml` at its root: the cwd for `check`/`sync`/`gc`/`compact`,
   `--repo` for `index`/`search`/`explain`), then the checkout's masora
   configuration (the `write.auto_base`
   chain — mappings on the normalized `origin` remote, then `default_base`,
   the same resolution the MCP tools perform) — and the command proceeds with
   the resolved directory, while a passed non-base root is refused with the
   smart remedy — the base configured for the current repo's `origin`
   remote, when one resolves (it never auto-corrects, exit 1 stands). For
   `sync` the gate precedes any diff or mutation: a refused run mutates
   nothing.
1. Discover `**/*.md`.
2. Parse each file: filename regex + ULID, frontmatter canonicalization,
   per-kind schema; `id`/`kind` must equal the filename's (`E-FILENAME`).
3. Base-wide `id` uniqueness (`E-DUP-ID`, §7.11).
4. `deleted.toml` shape (`E-TOMBSTONE-SHAPE`) and membership
   (`E-TOMBSTONED`, §7.10).
5. References per event: resolvable `targets`/`contradicts` must match the
   allowed target kind (`E-TARGET-KIND`) and lineage (`E-LINEAGE`); a
   verify's `snapshots` keys must equal the target claim's anchor-identity
   set (`E-ANCHOR`). Unresolvable references are `W-DANGLING` (tolerated
   across PRs); a `targets` ULID greater than the event's `id` is
   `W-SKEW` (§7.5–§7.7).
6. Cycle rejection over resolvable `targets` (`E-CYCLE`, §7.5).
7. `W-REPLAY` when structural claims exist and no provider is wired — at
   `check_base` level this is the pass-level warning; the CLI's separate
   replay pass (below) replaces it with per-claim outcomes when it runs.
7b. The normative-language lint over claim statements: a `semantic`, layer-1
   claim whose statement carries a normative marker (EN `should`/
   `it would be better`/`recommendation`/`consequence for`, FR `il faudrait`/
   `on devrait`/`il serait préférable`/`recommandation`) warns
   `W-CLAIM-NORMATIVE` — WARNING only, never a refusal; layer-2 and decision
   claims are exempt; the summary is not linted (statement only, FORMAT.md
   §5.1); paired backtick spans are exempt (span-mechanical: only matched
   pairs are blanked — an unpaired backtick and the text after it stay in
   the scanned text; fences pair like any span, blockquotes/smart quotes
   not exempt).
8. Activity fixed point, then per-lineage fold; a v2+ version without a
   founder is warned (`W-FOUNDER`) and excluded from resolution (§7.8).
9. The `same-as` semantic pass (DESIGN-replay-recheck-same-as.md §4), over
   ACTIVE same-as events only: the NEWEST active one per lineage validates
   its `canonical` — non-founder, same-lineage or tombstoned → `E-SAME-AS`
   (fail-closed); absent → `W-DANGLING` with the alias INACTIVE; more than
   one active → `W-SAME-AS-DUP` (newest by ULID wins). Then the lineage-
   level chain check on the FOLDED state: a lineage whose active canonical
   is itself actively aliased (A→B, or mutual A↔B — an event-level check
   cannot see mutual aliasing, so this is one hop, lineage-level) is
   `E-SAME-AS-CHAIN`; a refute of one side repairs the tree. An activated
   alias carries `alias_of` (the canonical lineage ULID) on the fold and
   the envelope.
10. Result: sorted diagnostics + one status envelope per lineage; exit 0
   clean, 1 errors, 2 warnings only.

Standalone `check` does no anchor resolution and no append-only diff — both
need git/provider context and belong to `sync`. Its proof replay is likewise
a separate pass, never part of `check_base`: the CLI runs a replay pass
AFTER validation with zero errors (`masora/replay.py`, design
DESIGN-replay-recheck-same-as.md §2.3(b)) when a cppgraph graph store is
discovered for the checkout (`--repo`, default the current directory —
owner decision §6.7: default ON, `--no-replay` opts out, `--replay` forces
on and errors when no store is discoverable, `E-REPLAY-NO-PROVIDER`). The
pass re-executes ONE proof per lineage — each structural lineage's newest
active version's recorded `proof_query` (older active versions and refuted
ones are not replayed: history carries no live verification) — against the
store and reports WARNING-ONLY outcomes —
`W-REPLAY-MISMATCH` when the recorded proof definitively no longer replays
(no status changes, no persisted suspect: check is stateless, statuses stay
exactly as authored), the re-scoped `W-REPLAY` when a claim could not be
evaluated (no provider, unreadable/behind-HEAD store, unsupported tool),
silence on a match (`proof_replay` in the summary: `"match"`, `"mismatch"`
or `"unknown"`). Existing
honest "proof not replayed" verifies are evaluated retroactively by the
pass — no backfill of the events themselves (design §5, m10). `sync` never
replays: its `check_base` gate stays provider-free and fast, and the
rebuild-determinism guarantee (SPEC.md:46) is untouched.

## Sync (`masora/sync.py`, §7.8–§7.10, MASORA_DESIGN.md §8)

The base directory is resolved (or refused, `E-NOT-A-BASE`) by the CLI's
pre-flight base gate — before this pipeline, before any diff or mutation: a
refused sync mutates nothing.

Pipeline (each step's failures abort with exit 1):

1. **Local check gate**: `check_base()`; errors block, warnings ride along.
2. **Git preconditions**: base dir must be the repository root, `origin`
   remote must exist, fetch, `origin/main` and the merge-base with HEAD
   (`E-GIT`, `E-NO-ORIGIN`, `E-MERGE-BASE`).
3. **Content diff by event id** against the merge-base and `origin/main`
   (§7.9): added / unchanged / rewritten / deleted. Identity is content —
   moves are invisible, squash-merges are harmless.
4. **Tampering**: a rewrite or partial deletion of a known id is
   `E-REWRITE`; a whole-lineage deletion is tampering unless the lineage is
   tombstoned in the local `deleted.toml` (`E-GC-UNAVAILABLE`) — tombstoned
   deletions are `masora gc`'s output and are accepted. A per-event deletion
   whose `(lineage, id)` pair appears in the local `[[deleted_events]]` table
   is `masora compact`'s output and is accepted the same way.
5. **Tombstone**: the local `deleted.toml` must be a content-superset of the
   merge-base's (`E-TOMBSTONE-SHRINK`).
6. **Founder rule**: every added v2+ claim needs its founder in
   `origin/main` or in the pending diff (`E-FOUNDER`, self-contained
   lineages, §7.8).
7. **Merged-result validation**: `origin/main` tree + local overlay +
   **union tombstone** re-validated with `check_base()` — this surfaces
   gc-vs-extension races (a PR extending a lineage another PR deleted)
   before publication, not just the PR diff (§7.10). Accepted gc deletions
   are applied to the merged tree: the tombstoned lineages' event files are
   removed from the origin side before validation.
8. **Publication**: one plumbing commit (merged tree, parent = `origin/main`)
   on the per-author branch `masora/<author>` (the slug derives from the base clone's git `user.name`; a missing identity is an E-GIT refusal), pushed `--force-with-lease`; PR opened or updated via
   `gh`, or the compare URL printed. Idempotent: when the branch already
   carries the pending set, nothing is pushed. In solo `--push` mode the push
   goes straight to `origin/main`, and events COMMITTED on local main but
   excluded from the selection are preserved: main is advanced to a
   preservation commit (the pushed tree plus the excluded event files), never
   reset back over them (H2). Deletions already PUBLISHED by another writer
   (origin/main's post-fetch tombstone table) are applied to the merged tree
   — a stale local main neither resurrects them nor bricks the sync; a NEW
   local event on a lineage tombstoned upstream still refuses at the
   merged-result check (the gc race is surfaced, §7.10).

Between the diff (step 3) and the tampering checks (step 4), the pending CLAIM
events run through the stacking audit (`masora/audit.py`, MASORA_DESIGN.md
§12): conservative heuristics — statement length, anchor count, anchors
spanning several files — decide nothing locally, only publication. Each
flagged lineage is named with its fired signals; `sync` refuses
(`E-SYNC-STACKED`) with the split remedy — split into one atomic note per
fact, remove the unpublished block claim with `masora gc --lineage <id>`
(never published — no tombstone), re-run sync —, mutating nothing.
`--allow-stacked` is the explicit human override: the refusal becomes a
per-lineage `W-SYNC-STACKED` warning riding the PR body and the flow
continues.

Without `--yes` the run is a PLAN: the pipeline executes through merged-result
validation (no step writes anything) and the pending set is printed in the PR
body's rendering — one line per event, the tombstone line, the warnings — then
sync exits 3: no branch, no push, no PR, no local ref mutation. `--yes`
publishes; it is the single confirmation gate of every mutating mode, like
gc's and compact's.

`--only <id…>` / `--exclude <id…>` filter the pending EVENT ADDITIONS before
the gates: `--only` publishes just the selected ids, `--exclude` everything
pending except them. Selectors match a pending addition by full ULID or by
unique prefix (an exact match wins; an ambiguous prefix is refused with the
candidates, a selector matching nothing is refused — `E-SYNC-SELECT` — so a
typo neither publishes everything nor excludes in silence); the two flags are
mutually exclusive. The stacked audit, the founder rule and the merged-result
validation run on the FILTERED set, and the merged overlay leaves the excluded
events' files out — the published branch is self-consistent without them.
Excluded events stay pending locally (a later plain `sync` publishes them).
Deletions already decided by gc (tombstone rows + removed files) are NOT
filterable — they always ride the sync. Plan mode prints the filtered pending
set with the counts and, for `--exclude`, the excluded ids, so the preview is
honest; `--yes` applies exactly the printed plan.

- `--push` (solo base): pushes the merged commit straight to `origin/main`
  and advances the local `main` — a mode selector, not a confirmation:
  `--push --yes` publishes, `--push` alone plans the push.
- `--drop --yes`: closes the PR (`gh` when available), deletes
  `masora/<author>` locally and remotely; the local `.md` files of dropped
  events stay on disk. `--drop` without `--yes` only plans the discard
  (exit 3, nothing touched).
- Exit codes: 3 plan printed (nothing written), 0 synced (the "no pending
  events" path keeps exit 0 in plan mode too), 1 errors, 2 synced with
  warnings.

## GC (`masora/gc.py`, §7.9–§7.10, SPEC.md Goals)

`masora gc <base-dir> --lineage <ulid>[…] [--yes]` deletes whole lineages on
explicit, confirmed request; it never suggests candidates (a fully-refuted
lineage is negative knowledge). Sequencing:

1. `--lineage` values must be well-formed ULIDs (`E-GC-ULID`), deduplicated.
2. **Pre-check**: `check_base()`; errors block (schema, tombstone shape, …)
   and nothing is mutated.
3. **Plan**: the lineage's event files (content-scanned — location plays no
   role), its fold status — a lineage with active (non-refuted) versions is
   deleted with `W-GC-ACTIVE` — and already-tombstoned requests as no-ops.
   Published-ness splits the plan: a lineage is PUBLISHED when at least one of
   its event files is in origin/main's tree (one read-only `ls-tree` of
   `refs/remotes/origin/main`; missing origin/main or no origin ⇒ everything
   is unpublished, a git failure is an `E-GIT` error — never a silent guess);
   an UNPUBLISHED lineage is labeled "unpublished — removed locally, no
   tombstone (origin/main never saw it)". Without `--yes` the plan is printed
   and gc exits 3 without writing anything.
4. **Mutation**: one `[[deleted]]` block per published lineage (`ulids` =
   every event ULID of the lineage) is appended to `deleted.toml`
   (append-only by content, §7.10); unpublished lineages' event files are
   unlinked with NO tombstone rows — the ledger records only what the shared
   repo knew. All lineages' event files are unlinked and emptied parent
   directories pruned. gc commits nothing — the deletion is an
   ordinary git commit left to the user, or travels through `masora sync`
   like any pending change.
5. **Post-check**: `check_base()` again; a failure is `E-GC-CHECK` (exit 1).
   Exit 0 deleted, 2 deleted with warnings.

## Compact (`masora/compact.py`, §6, §7.10, MASORA_DESIGN.md §6.2)

`masora compact <base-dir> [--yes]` compresses every lineage to its minimal
live witness set — the event files still contributing to the lineage's
current §6 fold state — dropping pure history (superseded versions, undone
events, inactive verifies) while losing nothing observable. Surviving files
keep their ULIDs and are untouched byte-for-byte, so merges and dedup by id
keep working. Sequencing:

1. **Pre-check**: `check_base()`; errors block and nothing is mutated.
2. **Witness selection** (`select_witness`, pure over fold events): per
   lineage it keeps EVERY eligible version's claim — active AND refuted
   (MASORA_DESIGN.md §12.16: the counterfactual `restored` consults refuted
   versions' relations) — each claim carrying the per-version context a
   future index build re-derives: identity, lineage, anchors, anchor
   fingerprints, unanchored flag and the establishing commit
   (`recorded_at.commit`). A refuted version also keeps its surviving
   refutation (the active refutes targeting it, pulled by the closure); an
   active version's own refutation history (a refute neutralized by an
   unrefute or a refute-of-refute) stays pure history — its activity is
   sustained by the absence of any surviving refute, the same way a kept
   verify's doubt/undoubt chain drops. On top of the versions: the founding
   claim, the effective version (the newest active eligible version; the
   newest eligible version when every version is refuted — `resolution:
   none`; the newest existing version when the lineage is founderless) with
   every active verify of it (their `source`s feed the envelope), and every
   active doubt on a kept verify. Every `same-as` event AND every refute
   targeting one is MUST-KEEP (the dedup pointer and its escape hatch
   survive any witness). The set is closed over
   `targets`/`contradicts` (a kept event's references must resolve) and over
   the active refute/unrefute/undoubt events targeting kept events (a kept
   event's activity must not flip); everything else is dropped. Correctness
   over compression: any ambiguity keeps.
2b. **Plan-level skip of aliased lineages** (DESIGN-replay-recheck-same-as.md
   §4): a lineage with an active `same-as` alias is compacted NOT AT ALL —
   no witness selection, no event removal, every version kept, for BOTH
   tombstoning and `--rehome` — and is named in compact's output ("N
   lineages skipped: aliased"). The fail-closed proofs stay valid
   regardless of plan regressions: `observable_state` and the tree-wide
   `_status_tuple` carry `alias_of` (a changed alias state diverges,
   `E-COMPACT-DIVERGE`, rather than silently compacting under a changed
   identity).
3. **The proof**: per lineage, `observable_state(fold_full) ==
   observable_state(fold_witness)` — displayed, restored, resolution,
   verification fields, sources, doubted and the activity state of every
   surviving version — under EACH context assignment the proof runs over
   (git-free, no git is ever spawned): the standalone posture (no provider,
   no git context) plus the all-match assignments exercising the §6.2
   tiered selection — every version `in_line`, then each refuted version
   promoted to `ahead`, under which the counterfactual `restored` fires, so
   a refuted version that would win the restored counterfactual on
   relations keeps proving it. The real per-version relations a future
   recall derives are preserved by keeping every claim event verbatim. Any
   divergence refuses the whole run fail-closed with `E-COMPACT-DIVERGE`
   (exit 1, nothing written). The rule is exercised by the brute-force
   suite: every acyclic event DAG at n ≤ 4 exhaustively plus sampled n = 5
   DAGs must fold identically before and after witness selection under the
   same assignments, and every fixture tree must compact with an unchanged
   per-lineage status (`tests/test_compact.py`).
4. **Tombstones**: an event is tombstoned only if the shared repo knows it —
   its ULID exists on `origin/main` or on the sync merge-base (the same git
   plumbing as sync's diff, no fetch; no remote/merge-base → no tombstones
   at all). Known dropped events land in `deleted.toml`'s `[[deleted_events]]`
   table (`{lineage, ulids}` blocks like gc's, append-only by content,
   union-merged by sync); the lineage itself stays alive, so `check` rejects
   re-added event ids only. Unpublished events (uncommitted or
   committed-but-unpushed, as of the last fetch) are deleted silently —
   nobody ever saw them.
5. **Plan/confirm**: without `--yes` the plan (per-lineage kept/dropped with
   the unpublished count, tombstone total, files before → after, and — with
   `--rehome` — the planned moves) is printed and compact exits 3 without
   writing.
6. **Mutation**: dropped event files are unlinked and emptied parent
   directories pruned (gc's helper); with `--rehome` the surviving files move
   into their canonical homes (below). compact commits nothing — an ordinary
   git commit, or `masora sync` like any pending change.
7. **Post-check**: `check_base()` again — a failure is `E-COMPACT-CHECK` —
   plus a tree-wide re-verification that every surviving lineage's status
   envelope is unchanged (a change is `E-COMPACT-DIVERGE`); both advise
   `git restore` (exit 1). Exit 0 compacted, 2 compacted with warnings.

**`--rehome` (layout migration, FORMAT.md §1)**: moves the surviving files of
every lineage into its canonical single home `YYYY-MM/<slug>-<lineage>` —
the directory holding the founder file (`<lineage>.claim.md`), renamed to
`<slug>-<lineage>` when it is still the bare `<lineage>` form (the slug is
`write.slugify_summary(founder summary)` — never empty), while a directory
that already carries a slug keeps it
verbatim — the slug is an immutable label. Every surviving file of the
lineage living in another month bucket (the pre-`event_relpath` write rule)
moves into that home and the vacated directories are pruned; the fold-proof
machinery does not apply to a pure rehome (no event is dropped, and `check`
is content-based — moves cannot change it — the post-check asserts anyway).
A rehome-only run writes no tombstones: files move, nothing is deleted; a
run that also drops events tombstones the drops per the rules above while
the survivors land in the canonical home. A lineage with no surviving
founder (founderless) has no canonical home to derive and is left untouched.
Already-canonical lineages are untouched, so a second run is a no-op.

Compact folds standalone (no anchor provider, like `check`): the effective
version is the newest active one. An index built with a fingerprint-matching
OLDER version may display that older version; its verifies of
non-displayed versions are dropped, so re-index after compacting a base
whose lineages resolve to older versions. Every eligible version's claim —
refuted ones included — survives with its anchors and establishing commit,
so the per-version context of §12.16 survives compaction.

## Explain (`masora/explain.py`, §6, FORMAT.md §5)

`masora explain <base-dir> <lineage-id> [--repo <path>]` and the `explain`
MCP tool render the complete story of ONE lineage, statuses included — the
canonical door that replaced the improvised rg-over-raw-files (raw event
files carry no status, so a refuted/doubted claim read as valid). The state
is computed FRESH from the lineage's event files (checker's discovery/parse
helpers — content-based; the index is never consulted, a stale index cannot
lie here): `check_base()` gates first (E-NOT-A-BASE, other base errors
refuse), then `resolve_lineage`/`fold_lineage` compute the tuple and the
fold with the providers from `--repo`/`repo_root` (no repo → anchor states
report `unknown`, never a guess). With a repo the git context is re-derived
LIVE with a fresh probe budget (§6.2 — explain's own ordering is
authoritative for its output): the per-version relations drive the same
two-tier sel, and the render surfaces the context explicitly — the
`off-version:` field (its own labeled field, never folded into the flags),
the `context:` line (`exact`/`degraded`) and each claim version's
`[established: <relation>]` marker in the event chain; without a repo
nothing is provable and no context renders. The render: the status tuple,
the effective version's summary/statement/questions, the anchors with their
current match state (matched/changed/not_found/unknown), the full event
chain in ULID order (each event one line: id, kind, writer, what it does
via the targets chain, `[established: …]`/`[refuted]`/`[inactive]` markers)
and the ACTIVE verify's evidence in full. An EVENT ULID (a non-lineage id —
a verify, doubt, refute, …) resolves to the lineage carrying it: the story
is the lineage's, never an empty render. An unknown id is
`E-EXPLAIN-UNKNOWN` (a clean diagnostic naming the lineage-ULID rule).
Nothing is written, ever. The graph registry (its `cppgraph` spawns serve
the anchor states) is closed when the story is built. This promotes
`explain (evidence-chain trace)` out of the TODO's out-of-scope list — the
advanced-tool list is now complete (`unrefute` shipped as the ninth MCP
tool, `history` as the tenth, `recheck` as the eleventh — see its row
below).

## History (`masora/history.py`, §6, FORMAT.md §6)

`masora history <base-dir> <id>` and the `history` MCP tool render the
EXHAUSTIVE event chain of ONE lineage — explain's full-audit sibling
(explain renders the effective story; history renders everything): every
version, verify, doubt, undoubt, refute and unrefute in ULID order, one
block each (kind, id, targets with what they name, provenance, timestamps,
reason, evidence, the activity treatment — `active` / `refuted by <ulid>` /
`inactive (undoubted by …)` / `inactive (target … inactive)` — and, on a
verify, explicit `doubted`/`refuted` markers), plus the folded status line
(displayed version, verification; the resolution renders `not evaluated`
with the fold's counterfactual labeled — history is provider-free, and an
anchor-dependent resolution is never presented as fact; the one
anchor-independent case, every version refuted, renders `none`). Read-only and
provider-FREE: the state is computed fresh over the same fold machinery as
explain (check_base gate, resolve_activity/fold_lineage — never the index),
and anchor states render `not evaluated`, never guessed. The id may be the
lineage ULID or any event ULID of the lineage; a unique lineage-id prefix
resolves, an ambiguous prefix is refused with the candidates listed
(`E-HISTORY-UNKNOWN`, the `E-EXPLAIN-UNKNOWN` precedent); a tombstoned
lineage renders its tombstone (the events are gone — the render says so).

## Recheck (`masora/mcp.py` `_tool_recheck`, DESIGN-replay-recheck-same-as.md §3.2)

`recheck` is guided re-verification of ONE claim version against the CURRENT
checkout + graph: the tool collects the fresh evidence mechanically — anchor
fingerprints (drift → `E-MCP-DRIFT`, BOTH verdicts refused: the agent decides
doubt vs a new claim version with the diff in hand, never an auto-doubt —
owner decision §6.3), fresh neighbour snapshots, and for a structural claim a
replay of the recorded `proof_query` over the Wave 1 machinery (match →
verify allowed with the replay evidence line; definitive mismatch/not_found →
the VERIFY verdict refused with `E-MCP-REPLAY`, nothing written, doubt still
allowed; provider unavailable or the recorded tool unsupported → BOTH
verdicts proceed via the honest "proof not replayed" two-step) — then
appends exactly ONE event via the existing verify/doubt write path
(`write_and_check`, same atomicity). verdict `verify` → a fresh `.verify`
(snapshots, `verified_at`, mechanical + agent evidence — the `reason`, when
given, becomes extra evidence context); verdict `doubt` → a fresh `.doubt`
targeting the displayed version's newest active verify (reason mandatory).
The id may be a claim version ULID (that version), the lineage ULID or any
other event ULID of the lineage (the displayed version); a unique lineage-id
prefix resolves, unknown/ambiguous → `E-HISTORY-UNKNOWN` (the history
precedent). The agent decides the verdict — never an auto-verdict. A thin
CLI wrapper `masora recheck <base-dir> <id> --verdict …` mirrors the tool
(like `history`). Semantic targets: no replay — fingerprint + suspect
evidence only.

## Index and resolution (`masora/index.py`, `masora/gitctx.py`, `masora/resolve.py`, MASORA_DESIGN.md §6.2, §5.4, §8)

The index turns the fold into the **computed status tuple** (`resolution`,
`verification`, flags) that standalone `check` can only report as `unknown`,
and adds FTS5 search. Section references are to MASORA_DESIGN.md.

- **Location** — one index per base × code repo:
  `<masora_home>/indexes/<base-slug>-<base-path-hash12>/<repo-slug>-<repo-path-hash12>.db`,
  where each hash is sha256 of the ABSOLUTE resolved path (base path and repo
  path alike — two same-named bases in different homes never share an index);
  slugs are the canonical `masora/config.py:slug()` shared with `setup`
  (`masora/config.py:indexes_root()`, `MASORA_HOME` relocates it like
  everything else). Index paths include the base-path hash; any database
  outside this layout is an orphan — never read (a missing index is "no
  index": `E-IDX-NOINDEX` / an auto rebuild) and deletable at will.
- **Full rebuild only** (§8: disposable, git is the single durable store): the
  build writes a fresh DB (WAL mode) under a UNIQUE temp name next to the
  target (pid + uuid — no cross-build unlink races) and `os.replace`s it
  in; a corrupt or foreign-schema existing DB is discarded with `W-IDX-CORRUPT`
  on `index` and refused with `E-IDX-CORRUPT` on `search` (read-only surface —
  rebuild instead). Deleting the DB at any time is always safe; `search`
  without one is `E-IDX-NOINDEX`.
- **Gate**: `build_index` runs `check_base()` first — a base with errors is
  refused (the check's own diagnostics are reported); warnings ride along.
  The build's provider registries are memoized per
  `(provider, identity)` (M2): the fingerprint/edge evaluation of
  `compose_outcomes` (run for the degraded counterfactual AND again inside
  `resolve_lineage`) hits the underlying provider (the `cppgraph
  fingerprints` spawn) once per anchor.
- **Git relation adapter** (`masora/gitctx.py`, §6.2): once per build, the
  asking line is resolved from the `--repo` checkout with three LOCAL git
  reads and no fetch (`asking_line`: HEAD, current branch, the branch's
  upstream ref AS PRESENT LOCALLY, the shallow flag); then every claim
  version's establishing commit (`recorded_at.commit`) gets its relation
  against the asking HEAD — `in_line` (ancestor-or-equal, HEAD-equal
  included), `ahead` (proper descendant ALSO ancestor-or-equal of the
  upstream ref — detached HEAD or a missing upstream means no ahead is
  provable), `out_of_line` (provably neither) or unprovable (`relation =
  None`: no commit, shallow clone, missing object/failed probe, or the probe
  budget; `relation_unknown` when a probe failed after not-in_line was
  proven — the proven half is never demoted). Probes are
  `git merge-base --is-ancestor` (exit 0/1; any other exit is a failure,
  never a no), memoized per ORDERED sha pair, sharing ONE budget per build
  (`PROBE_BUDGET`, 1024 spawns); lineages are processed in ascending
  lineage-id order and versions in ascending ULID order, so the budget is
  deterministic. Tier-1 candidates additionally get the `ancestors` maxima
  input from pairwise probes among themselves (a blocked/failed pairwise
  probe is INCOMPARABLE — it never demotes a proven relation). The contexts
  flow into `resolve_lineage(contexts=…)` (the pure two-tier `sel`).
- **`context_ordering`** (`gitctx.context_ordering`, §6.2): per lineage,
  `degraded` iff some version's context is unprovable (`relation_unknown`
  does NOT count) AND hypothetically promoting it to `in_line`/`ahead` or
  demoting it to `out_of_line` (no ancestry edges — the strongest hypothesis)
  would change the fold's observable result (displayed, shadow, restored);
  `exact` otherwise. `off-version` is out of scope (its guard needs a
  PROVABLE relation). A build with degraded lineages emits ONE
  `W-CTX-DEGRADED` warning (exit 2) naming the count and the remedy (rebuild
  from a full clone / raise the budget); `masora status` repeats it per
  index.
- **Resolution** (`masora/resolve.py`, pure): per lineage it reuses
  `fold.resolve_activity` (fixed point before folding) and `fold.fold_lineage`
  (refute/unrefute/doubt rules, founder-absent exclusion, the §6.2 selection
  `sel` over composed per-version anchor outcomes — `match`/`mismatch`/
  `not_found`/`unavailable` — from `compose_outcomes`) and assembles the
  tuple: `resolution` via `apply_precedence`
  (`none` > `unknown` > `current`/`restored` > `stale`), `verification` as
  `verified(<source>)`/`unverified`, flags `suspect`/`doubted`/`pending`/
  `unknown`/`unanchored`/`off_version`. A founderless-only lineage maps to
  `unknown` (no eligible version to display). Unanchored claims skip
  fingerprint resolution: always surfaced, `current`, flagged `unanchored`.
- **Provider registry** (injectable): `Mapping[kind -> callable | None]`; the
  callable is `(kind, identity) -> fingerprint | None` where a missing/None
  registry entry means the provider is **unavailable** (the anchor cannot be
  evaluated) and a callable returning None means the anchor is **not_found**
  (definitive absence — it fails to match, older versions still candidates).
  The per-version composed outcome decides: an `unavailable` version shadows
  (`unknown`) only when it would win sel over the matches (§6.2 rule 6), a
  `not_found` fallback can grant `off-version` (rule 5).
  Edge snapshots are a second registry `(kind, identity) -> {edges,
  neighbours} | None` used by `suspect`.
- **Suspect** (§12.4): the displayed version's newest observation (the newest
  active verify's snapshot, else the claim's write-time snapshot) is compared
  per anchor over the union of recorded and current neighbours — own edge-set
  hash or any neighbour hash added/removed/changed ⇒ `suspect`; composes with
  `stale`. A kind with no edge provider never fires suspect (with only the
  `file` provider it never fires); an edge provider answering `None` (symbol
  gone) does.
- **Pending** (§8): events whose id is not in `origin/main`'s tree (content
  identity like sync, via `git ls-tree`) flag their lineage `pending`;
  computed only when `origin/main` resolves.
- **Providers shipped** (`index.py`): the `file` provider — sha256 of the
  whitespace/comment-normalized content of the repo-relative path in the
  `--repo` checkout, so a reformat does not stale claims (§5.2): terminated
  `/* … */` block comments (inline or spanning lines) removed, then blank
  lines and full-line `//`/`#` comments dropped, whitespace runs collapsed; an
  unterminated `/*` is content. Inline `//` is not stripped (`//` occurs in
  URLs/strings mid-line).
- **`code` provider** (`masora/cppgraph.py`): fingerprints code anchors by
  spawning `cppgraph fingerprints --repo <path> [--symbol <scip> ...]` — one
  versioned JSON document (contract v1) whose per-symbol entries carry
  `found`, the definition fingerprint and the edge snapshot (`edges` + 1-hop
  `neighbours`); masora NEVER opens `<repo>/.cppgraph/*.graph.db`, the
  document is the only surface. `--no-cppgraph` forces file-only. The anchor
  identity is the SCIP symbol string recorded per FORMAT.md §4 —
  opaque-but-structured, matched verbatim by cppgraph (no fuzzy resolution in
  v1); the definition fingerprint is sha256 of the whitespace/comment-
  normalized definition-range source and the edge-set fingerprint is sha256
  of the sorted distinct callee SCIP strings from `calls` edges — the math
  lives cppgraph-side, byte-for-byte pinned by its parity tests. A symbol the
  document reports `found: false` for is `not_found` (fails to match).
  **Spawn discipline**: 2 s wall-clock timeout, stdin detached, the process
  tree killed on timeout, an stdout cap, the binary located via PATH; ANY
  failure — absent binary, non-zero exit, timeout, unparsable output, unknown
  `contract_version` or a `symbol_format` other than the learned constant —
  makes the provider unavailable (`unknown` shadows + `W-IDX-GRAPH`), never a
  guessed value. A per-identity spawn failure after a successful probe
  re-evaluates the whole build/explain with the code provider disabled (a
  None would read as `not_found` and guess `stale`). **Graph
  currency policy (§5.2)**: masora owns the refusal decision — the document's
  `graph_source_commit` must equal its `repo_head`, decided once at registry
  construction — on mismatch, missing commit/HEAD, or a failed spawn, ALL
  code anchors are unavailable (`unknown` shadows; a warning
  `W-IDX-GRAPH` states why when code anchors exist) — never per-anchor, since
  the registry contract has no per-anchor availability channel (callable None
  = `not_found`) and §5.2 refuses fingerprints from a stale graph wholesale.
  A missing graph store is silent `unknown` (cppgraph is optional, SPEC.md);
  the used graph commit is exposed as `result.graph_commit` and in the index
  meta (`graph_commit`, `graph_db`). The registry feeds both the fingerprint
  registry and the edge-snapshot registry, so `suspect` (§12.4) fires for real
  on call-neighbourhood drift. Two further public-CLI spawns: write-time
  anchor resolution (`cppgraph find <fragment> --json` — unique fragment →
  the exact identity, ambiguous → the candidate list, the user re-invokes
  with one) and structural-proof replay (`cppgraph who_calls` /
  `what_it_calls` proofs replay through `callers`/`callees --json
  --full-symbols --no-exclude-tests`, the raw edge universe, compared
  against the recorded `expect`; a tool with no public `--json` mapping, a
  truncated list or a spawn failure is the honest two-step — never a guess,
  never a refusal).
- **Schema**: `meta` (schema_version, base_path, repo_path, base_head,
  graph_commit, graph_db, built_at), `lineages` (status-tuple columns +
  `off_version` + `context_ordering` + `alias_of` — the same-as alias's
  canonical LINEAGE ULID, NULL on every normal lineage — + `home`: the
  founder file's parent directory AS RECORDED (no slug rewrite), NULL on a
  founderless lineage, the founder's directory winning on a split — the
  list-stale zone filter's only consumer, never rendered), `versions` (refuted flag +
  summary/statement per claim version + `relation` — the §6.2 git context
  label, NULL when unprovable — + `established_commit`, the version's
  establishing `recorded_at.commit`), `anchors` (provider/identity/
  fingerprint per version), FTS5 virtual table `search` (summary + statement;
  unicode61 tokenizer → case/accent-insensitive; lineage/version unindexed) and
  the per-question FTS5 table `questions` (question; version + question_ordinal
  unindexed) — one row per claim question (FORMAT.md §4), and the
  per-keyword FTS5 table `keywords` (keyword; version + keyword_ordinal
  unindexed) — one row per claim keyword (the alternate vocabulary, FORMAT.md
  §4), so the matched question/keyword text can be surfaced. Schema version 9
  (a foreign-version DB is
  refused with `E-IDX-CORRUPT` and `masora index` rebuilds — the index is
  disposable; §12.16(p): a schema bump needs no migration, rebuild the
  index; bases without questions/keywords rebuild cleanly. The auto-build
  surfaces — the MCP read tools and `masora list-stale` — REBUILD a
  missing or older-schema index instead of refusing it (never an
  `E-IDX-CORRUPT` to the user on an old index); a NEWER stored schema keeps
  the `E-IDX-CORRUPT` outdated-binary refusal — an auto-rebuild would
  ping-pong with the newer install). Versions carry
  the layer-2 marking columns (`layer`, `origin`, `entry_kind`, `task_id`,
  `revision`, `error_class`, `reprocase` — docs/FORMAT_AMENDMENT_LAYER2.md);
  the keyed layer-2 lookup is an equality filter on the effective versions
  (`search_layer2_capped`, surfaced as `masora search --layer2-*` flags and
  the MCP `search` `layer2` mapping), and `masora facts` emits layer-1 only.
  Tombstoned lineages (and tombstoned event ids) are excluded.
- **Search union**: `search_index` runs the content MATCH (summary +
   statement only — questions/keywords never dilute it) plus the questions
   and keywords MATCHes, and unions the hits by version; each `SearchHit`
   carries `matched_questions` and `matched_keywords` (the distinct matched
   texts, ordinal order) — a question/keyword-only hit surfaces its version's
    content row; the CLI and MCP `search` render a `matched question:` /
    `matched keyword:` line per match and every hit group ends with
    `details: masora explain <lineage>` (the door to the full story). The
    `*` query is the match-all sentinel: it bypasses FTS and returns one hit
    per indexed lineage — its displayed version (its newest version when none
    is displayed) — with empty matched questions/keywords, mode-independent.
    Recall filtering (§6.2, §12.16(f)/(h)): the FTS matches every version,
    the DEFAULT result filter keeps hits on the lineage's effective version
    (the displayed version; the newest for `none` lineages — negative
    knowledge stays findable, matching the facts behavior); the explicit
    `any_version` mode (MCP `any_version`, CLI `--any-version`) keeps hits on
    EVERY ACTIVE version instead — for archaeology of off-train knowledge —
    and refuted versions are never hits there (a future `history` tool owns
    refuted archaeology). Hits on an actively-aliased lineage (a `same-as`
    alias, `alias_of` non-null) are HIDDEN in every mode — the duplicate's
    knowledge displays from its canonical lineage — and surface only in the
    "N more matched, deduplicated" note; `masora explain` reaches them on
    demand (owner §6.5). Every hit carries the v6 context: the hit version's
    OWN git relation (rendered `[established: <relation>]`, never borrowed
    from another version) and the lineage's `off_version` (in the flags) +
    `context_ordering` (rendered `[context: degraded]` on the lineage
    header). `masora
    facts` is untouched by the matching vocabularies: the JSON shape carries
    no questions/keywords (questions serve matching, not the envelope).
- **Rebuild trigger awareness**: the build stores the base's git HEAD plus
  the code state it fingerprinted (`repo_head`, `graph_commit` in meta) and
  the build moment (`built_at`, UTC ISO); `index_stale()` compares four axes
  at read time — base HEAD, the `--repo` HEAD, the `cppgraph fingerprints`
  spawn's indexed commit (unknown sides skipped, pre-provider index rows
  never warn), and filesystem freshness: the newest mtime across the base tree's event
  files and `deleted.toml` against `built_at` (~2 s tolerance) — which is
  what catches UNCOMMITTED `note` writes that move no git HEAD (an index can
  otherwise stay frozen while `masora facts`/`search` silently miss the
  just-written claim). `search` (CLI and MCP) renders the axis's reason in
  `W-IDX-STALE`; one walk of the base tree per read, no caching.
- **CLI**: `masora index <base-dir> [--repo <path>] [--no-cppgraph]` prints
  the graph commit served through the `cppgraph fingerprints` spawn, counts
  by status;
  `masora search [<base-dir>] <query> [--repo <path>] [--any-version]` runs
  FTS and renders `lineage [resolution verification flags]` + matched
  versions with their `[established: …]` context suffixes (MCP tools come
   later); `--symbol <name>` (MCP: the search tool's `symbol` field) replaces
   FTS with a pure index lookup on the anchors' `identity` — exact match
   first, a substring fallback otherwise, no cppgraph needed — with hits
   rendering exactly like FTS hits. When `base_dir` is omitted the base is resolved by the shared
   gate's order — the hinted directory itself when it holds `base.toml`
   (`--repo`, else the cwd), then like `masora facts` (mappings on the
   normalized origin remote, then `default_base`); an
   unresolvable checkout refuses with `E-NOT-A-BASE` and the cause-specific
   remedy — the same pre-flight gate every base-taking CLI command runs.
  Exit codes: index
  0/2 warnings/1 errors; search 0 (results or no match) / 1 (no or unusable
  index) / 2 (invalid query syntax, `E-IDX-QUERY`).

## Setup and user configuration (`masora/setup.py`, `masora/config.py`, MASORA_DESIGN.md §9)

`masora setup --base <url>[#<path>]` onboards a base in one command:

1. Parse the spec: `#<path>` marks a base living in a sub-directory of a
   shared repo; the fragment must be a relative path inside the repo
   (`E-SETUP-ARG`). The base name (`[bases.<name>]` key) is derived from the
   remote's last path segment, sanitized to `[a-z0-9_-]`.
2. Clone into `~/.local/share/masora/bases/<name>` — never inside a code
   repo — with a partial clone
   (`git clone --filter=blob:none --sparse`), then, when a path is given,
   `git -C <dest> sparse-checkout set <path>` (the base directory is the
   sparse-checkout root), otherwise the sparse restriction is lifted
   (`sparse-checkout disable`) so the whole event tree is checked out. An existing clone of the same remote (compared
   after normalization) is reused, making a re-run idempotent
   (`E-SETUP-CLONE`, `E-SETUP-DUPLICATE`). Every git spawn goes through
   `masora.sync.git_env()` — no inherited repo-location `GIT_*` variables.
3. Read the base's self-description, `base.toml` at the base directory's
   root (`E-SETUP-NO-TOML`):

   ```toml
   name = "Team Query"                     # display name, non-empty string
   code_remotes = ["github.com/org/repo"]  # git remotes this base serves
   ```

   Both keys are mandatory and no other key is accepted (`E-SETUP-SCHEMA`).
4. Write `~/.config/masora/config.toml` (`E-SETUP-WRITE`) or merge into it:
   the `[bases.<name>]` entry `{remote, path?, branch}` (`branch` read from
   the clone's HEAD) plus one `[[mappings]]` block per `code_remotes` entry,
   `code_remote` stored in normalized form. Remotes are matched after
   normalization (`masora.config.normalize_remote`: lowercase host, no
   scheme, no user/port prefix, no trailing `.git`). Existing entries,
   mappings and unknown keys are preserved; a merge adds the new name to the
   mapping's `bases` list. Re-running against the same remote (normalized
   equality) updates the entry in place; the same name with a different
   remote is refused (`E-SETUP-DUPLICATE`). The writer re-emits the parsed
   TOML:
   comments in a hand-edited config are not preserved, and a value the
   writer cannot serialize (e.g. a TOML date) is `E-SETUP-CONFIG`.
5. `MASORA_HOME` relocates everything for special cases
   (`$MASORA_HOME/config.toml`, `$MASORA_HOME/bases/<name>`); unset, the
   default paths above apply.

## Init (`masora/init.py`, MASORA_DESIGN.md §9)

`masora init [<base-dir>|--here] --name <name> [--code-remote <url>]… [--force]`
creates a new base locally in one command: a self-contained git repo whose
`main` is ready to hold the event tree. Target refusals (`E-INIT-TARGET`): the path exists as a
file, is non-empty without `--force`, or already holds `base.toml` — an
existing base is never overwritten, `--force` or not. It writes `base.toml`
in exactly the shape `setup` reads (`name` + `code_remotes`, each
`--code-remote` stored normalized via `config.normalize_remote` and
deduplicated, `E-INIT-ARG` when a value does not look like a git remote),
gates the fresh tree through `check_base()` before anything is committed
(`E-INIT-CHECK` — a forced directory must not hold stray event files or a
`deleted.toml`), then runs `git init -b main` + first commit
("masora init: base <name>"); `E-INIT-GIT` surfaces git failures cleanly
(most often a missing git identity). Every git spawn goes through
`sync.git_env()`. It prints the exact next command,
`masora setup --base <path>`, plus one line of framing: init works locally;
publishing the base to a shared repo is the user's git work, and
`masora setup --base <url>` is the onboarding step once the URL exists.
Slug interplay: none — lineage directories come from writes (FORMAT.md §1).

## MCP server and write path (`masora/mcp.py`, `masora/write.py`, MASORA_DESIGN.md §10.4, §13)

`masora mcp` runs a **hand-rolled minimal MCP server** over stdio — no SDK, no
new runtime dependency (MASORA_DESIGN.md §12.9). Transport: newline-delimited
JSON-RPC 2.0 (one message per line in, one response line out), stdin/stdout,
nothing else on the stream; protocol anomalies go to stderr as `W-MCP-PROTO`.
Protocol version is pinned to `2025-06-18`, negotiated the standard MCP way:
the `initialize` result always carries it (a client advertising another
version decides whether to keep talking to it); malformed `initialize` params
are `-32602`.
The method surface is exactly `initialize`, `notifications/initialized`,
`tools/list` and `tools/call` — no resources/prompts/sampling. Error mapping:
malformed JSON → `-32700` (id `null`) and the loop **continues**; a parseable
non-request → `-32600`; unknown method → `-32601`; unknown tool / bad
`arguments` → `-32602`; an unexpected tool crash → `-32603` (the server
survives). Tool-level failures are MCP tool results with `isError: true` and
the diagnostic code in the text — never protocol crashes.

Tools (all results are terse deterministic text; the client passes repo
context per call — the server does no repo discovery):

| Tool | Params | Behaviour |
|---|---|---|
| `note` | `statement`, `summary`, `repo_root`; optional `base`, `anchors[]`, `unanchored`, `unanchored_reason`, `class`, `proof_query`, `source` (`human`\|`llm` — `graph` is not writable via MCP), `name`, `effort` (llm only), `cost_tokens` | Writes the lineage's v1 claim. Anchor refs resolve via the graph provider (exact SCIP match, else case-insensitive substring; `ambiguous`/`not_found` → `E-MCP-ANCHOR`, nothing written — FORMAT.md §6); the proof_query schema is published in the tool's `proof_query` property description (full contract FORMAT.md §4). Field validation reports ALL failures in ONE response — anchor refusals (every bad ref, in ref order) plus the dry schema pass's field diagnostics (field order) — so one resubmission fixes everything. Fingerprints + snapshots are recorded at write time (`cppgraph.py`); a broken provider → `E-GRAPH-PROVIDER`, a graph behind HEAD or of unverifiable currency → `E-GRAPH-STALE`, an absent graph store → `E-GRAPH-ABSENT` with the synthesized store-absent sentence (§5.2, §12.18). Without anchors only an explicit `unanchored: true` + reason writes. `source: human` self-signs `name` from the base repo's `git config user.name` (absent when unset); llm takes `name`/`effort` from the tool params; effort on a non-llm source → `E-PROVENANCE`. |
| `resolve_anchors` | `anchors[]`, `repo_root` | Dry anchor resolution — the exact resolution step `note` performs at write time (`_resolve_one_anchor`, no parallel logic), one result line per ref in input order: the resolved SCIP identity, or the refusal diagnostics (ambiguous candidates, a deterministic did-you-mean when the submitted id is a strict prefix of exactly one existing id, the not-found reason). Fail-closed: resolution stops at the first provider failure (the remaining refs report nothing — the registry is unusable). Nothing is written, nothing is fingerprinted into a note; `isError` reports whether any ref failed alongside the refs that resolved. |
| `verify` | `id`, `evidence[]`, `repo_root`; optional `base`, `source`, `name`, `effort` | Targets the claim version (a lineage id rides the fold to its displayed version; unknown → `E-MCP-UNKNOWN-ID`). Re-fingerprints the claim's immutable anchor set at verify time — drift → `E-MCP-DRIFT` ("write a new claim version", §6.3); records fresh per-anchor snapshots and `verified_at {commit, graph_commit}`. |
| `doubt` | `id`, `reason`, `repo_root`; optional `base`, `source`, `evidence[]`, `name`, `effort` | Targets a `.verify` ULID, or a lineage → the active verify of its displayed version; none → `E-MCP-UNKNOWN-ID`. |
| `undoubt` | same params as `doubt` | Targets the doubt event's ULID only (no lineage form). |
| `refute` | same params as `doubt` | Targets any event ULID, or a lineage → its displayed version. |
| `unrefute` | same params as `doubt` | Targets the refute event's ULID only (no lineage form) — the inverse move of refute, the way undoubt relates to doubt (FORMAT.md §5.4); the refuted version becomes a display candidate again. |
| `search` | `query` or `symbol` (mutually exclusive); optional `any_version`, `base`, `repo_root` | `query`: FTS over the index (auto-**built when missing**, never rebuilt when merely stale — rebuilds are owned by the SessionStart hook and by masora sync/gc at their `--yes` exits); a call WITHOUT `repo_root` reuses an existing code-repo-keyed index for the base when one exists (no duplicate base-keyed index, no second probe budget); `W-IDX-STALE` is surfaced in the result text; statuses rendered per lineage. Default filter: the displayed version of each matching lineage (the newest for `none` lineages); `any_version` searches ALL ACTIVE versions, each hit with its own git relation — refuted versions are never searched (the `history` tool owns refuted archaeology). `symbol`: pure index lookup on the anchors' `identity` (exact SCIP string first, substring fallback) — hits render exactly like FTS hits. |
| `list_stale` | optional `base`, `repo_root`, `flag` (`stale`\|`restored`\|`unknown`\|`degraded`\|`suspect`\|`doubted`\|`pending`\|`unanchored`\|`off-version`), `zone`, `limit` | Two labeled lists (§12.16(f)/(g)): `re-check (N):` — stale/restored/unknown lineages plus `degraded` context ordering (actionable: worth re-verifying on this checkout) — and `not applicable here (N):` — off-version lineages (the knowledge lives on another version line); `no stale lineages` when both are empty. The filters NARROW the listed population, never widen it: `flag` is a row predicate within the population (stale/restored/unknown = the resolution; degraded = the context ordering, which may match BOTH lists — documented overlap; suspect/doubted/pending/unanchored = the boolean column; off-version = the not-applicable list); `zone` is a case-folded substring against the home directory AS RECORDED (full path or basename; no home → never matches; filter-only, never rendered); `limit` caps the rendered rows (re-check rows first) and reports the omitted count — absent, the lists are unlimited. W-IDX-STALE rides the result when the index is behind the state it describes. The identical listing is the CLI command `masora list-stale <base-dir> [--repo] [--flag] [--zone] [--limit]` (one shared `stale_result_lines` renderer — zero drift; the CLI auto-builds a missing/old-schema index, `--repo` omitted reuses an existing index for the base, else the cwd). |
| `explain` | `lineage`; optional `base`, `repo_root` | The fresh one-lineage story (E-EXPLAIN-UNKNOWN on an unknown id); with a repo the git context is re-derived live with a fresh probe budget and surfaced — the `off-version:` field, the `context:` ordering line and per-claim `[established: <relation>]` markers. |
| `history` | `id`; optional `base`, `repo_root` (`repo_root` is base-RESOLUTION context only — history never opens the graph provider) | The EXHAUSTIVE event chain of ONE lineage — every version, verify, doubt, undoubt, refute and unrefute in ULID order, one block each with its own activity treatment (`active` / `refuted by <ulid>` / `inactive (…)`) and per-verify `doubted`/`refuted` markers, plus the folded status line (displayed version, verification; resolution renders `not evaluated` with the counterfactual labeled, `none` when every version is refuted) as the footer; anchor states render `not evaluated`. Read-only, computed fresh over the fold — never the index, no provider. The id may be the lineage ULID or any event ULID of the lineage; a unique lineage-id prefix resolves, an ambiguous prefix returns the candidates; unknown → `E-HISTORY-UNKNOWN`. |
| `recheck` | `id`, `verdict` (`verify`\|`doubt`), `repo_root`; optional `base`, `reason`, `evidence[]`, `source`, `name`, `effort` | Guided re-verification of ONE claim version against the CURRENT checkout + graph (DESIGN-replay-recheck-same-as.md §3.2): the tool collects the evidence mechanically — anchor fingerprints (drift → `E-MCP-DRIFT`, BOTH verdicts refused — owner decision §6.3: doubt vs a new claim version is the agent's call, never an auto-doubt), fresh neighbour snapshots, and for a structural claim a replay of the recorded `proof_query` (match → verify allowed with the replay evidence line; definitive mismatch/not_found → the VERIFY verdict refused `E-MCP-REPLAY`, nothing written, doubt still allowed; provider unavailable or tool unsupported → BOTH verdicts proceed via the honest "proof not replayed" two-step) — then appends exactly ONE event via the verify/doubt write path. verdict `verify` → a fresh `.verify` (snapshots, `verified_at`, mechanical + agent evidence); verdict `doubt` → a fresh `.doubt` targeting the displayed version's newest active verify (reason mandatory). The id resolves like history (claim version ULID / lineage ULID / any event ULID; unique prefix resolves; unknown/ambiguous → `E-HISTORY-UNKNOWN`). The agent decides the verdict — never an auto-verdict. |

The `note` tool has two modes (Phase 9 W1). Founder (no `lineage`) writes
the lineage's v1 claim as before — its response, field order and refusal
ordering are unchanged. Amendment (`lineage`: the lineage ULID, a claim
version ULID, any event ULID of the lineage, or a unique lineage-id prefix)
writes a NEW claim version of the resolved lineage: `id != lineage` and
`reason` mandatory (enforced by the dry schema pass, no pre-check). The
dedicated resolver runs BEFORE the anchor pass — an unknown lineage never
spends a graph spawn; no displayed version is required, so a fully-refuted
lineage stays amendable. Refusal order: resolve (`E-MCP-AMEND-UNKNOWN` on
unknown/ambiguous/founderless, the tombstone ledger consulted BEFORE the
unknown-id refusal, keyed on the input id — `E-TOMBSTONED` with the
new-lineage remedy) → alias (`E-MCP-ALIASED` when an active `same-as` points
the lineage at a canonical twin — amend the canonical instead; a dangling
alias does not refuse) → founder-absent → tombstone → inheritance → anchors.
Inheritance (D2, uniform rule: caller restatement wins per field, omission →
inherited) reads the displayed version — the newest eligible version by ULID
when nothing displays — and copies `class`, the layer-2 block
(all-or-nothing), `evidence` (when the source is layer-2 or `class:
decision`), `questions` and `keywords` (D1); `proof_query` is NEVER
inherited — a structural amendment requires a fresh one (`E-PROOFQUERY`).
`format_version` is 2 when the version is layer-2 or the effective class is
`decision` (D3 — the MCP `class` argument validates `structural`/`semantic`
only, but an inherited class may be `decision`). The new version is born
`unverified` and the response states it, with the read-only index-staleness
note (`W-IDX-STALE` wording — the index is never auto-built) and, for an
unanchored amendment, the one-way drift-detection loss (D7). The fold
(`fold.py`), FORMAT.md and the schema layer are untouched: an amendment is
an ordinary appended `.claim` event that folds, displays and verifies
exactly per §6. Phase 9 W3 adds the pre-write duplicate-candidate sweep:
after the shared pass exists and before the write, `dupes.py` (pure scoring,
no I/O — the sweep keeps check posture over the fold envelopes' DISPLAYED
versions and never opens the search index, so a fresh clone behaves
identically) scores each lineage against the note; the candidate lines and
the `W-DUP-CANDIDATES` warning append AFTER the W1 closing notes (the
founder response's byte-identity is deliberately relaxed once candidates
fire), the whole pass is advisory — any failure degrades to no lines and the
write proceeds.

The write path (`masora/write.py`) is shared by all SIX write tools:
`resolve_base()` honours an explicit `base` parameter first (a caller-provided
base always wins), then matches the code repo's `origin` remote (normalized via
`config.normalize_remote`) against the user config's `[[mappings]]`, then
`default_base` — otherwise `E-MCP-NO-BASE` refuses with the remedy for its
cause: an omitted `repo_root` is told to pass the repo (the base resolves from
that repo's origin remote), an unmapped repo is told to run
`masora setup --base <url>` in the checkout or pass an explicit `base` (§9: it
never guesses); ULIDs come from
`ulid.new_ulid()` (monotonic in-process); every event write tool-captures the
optional `lines` fork-point stamp (FORMAT.md §4, `write.capture_lines()`):
per ref of the FIXED capture set of the CODE checkout — the HEAD's upstream
and the repo's default branch (`origin/HEAD`), deduplicated — `git
merge-base <establishing commit> <ref>`; a ref whose merge-base fails is
omitted silently, no success at all omits `lines` entirely (absence IS the
unknown value). The stamp is
never an agent-facing argument (no write tool accepts one), and CONTEXT only:
nothing in the fold, the index or gitctx reads it; the event dict is
pre-validated with
`schema.validate_event` and secret-scanned — high-confidence credential shapes
in `summary`/`statement`/`reason`/`name`/`unanchored_reason`/`evidence`, the
question/keyword items and `proof_query.args`/`expect` (stringified) are
refused with
`E-WRITE-SECRET`, nothing written (discussing passwords passes: naming
fields, short or single-class values) —, then emitted in the canonical block
style (plain keys,
quoted identity/hash values, JSON-style control-char escaping —
`emit_event()`), written ATOMICALLY (temp file in the same directory +
`os.replace` — a concurrent session's `check` never sees a half-written
event) to
`<YYYY-MM>/<slug>-<lineage>/<id>.<kind>.md` — extensions join the lineage's
existing directory, founders create it in their month — after a shared
`check_base` pre-check
(nothing is written onto an invalid base), and followed by a post-write
validation — incremental (M3): ONE shared full-base pass per write (the MCP
write tools compute a single `write.checked()` result for target resolution
AND the pre-check), and the post-check validates the written file re-parsed
from disk plus the global invariants one new event can break (duplicate ids,
tombstone conflicts, the new record's references against the target files);
a post-check failure unlinks the just-written file and reports the
diagnostics, so a tool never returns success on an invalid tree (FORMAT.md
§6 atomicity). Every git spawn goes through `sync.git_env()` (which also
sets `GIT_TERMINAL_PROMPT=0`) and `sync.run_git()` — a mandatory timeout
(short for local ops, longer for fetch/clone, per-call constants in
`sync.py`) with `TimeoutExpired` and a missing binary (`FileNotFoundError`)
mapped into the caller's E-GIT-family diagnostic, never a traceback, never a
hang; `MASORA_HOME` relocates config, bases and indexes as everywhere else.

## Facts command (`masora/facts.py`, docs/CPPGRAPH_INTEGRATION.md)

`masora facts --repo <path> [--symbol <scip-string>]` is the Masora side of
the cppgraph injection contract (docs/CPPGRAPH_INTEGRATION.md, contract
version 3, v4 when the base holds an active alias): strictly read-only (no index build, no git network access), it
resolves the base via `write.auto_base()` (mappings on the normalized
`origin` remote, then `default_base` — the same chain the MCP write tools
use, minus the explicit parameter the contract forbids), reads the existing
index and prints ONE compact JSON document per the contract:
`{contract_version, repo_head, graph_commit, stale_warning, facts[]}` — each
fact carrying the status tuple, the effective version's provenance (`source`,
`name`, `effort`), its full anchor-identity list (`anchors`) beside
`anchors_matched`, and the git-context stamps of the DISPLAYED version.
Contract version 4 (docs/CPPGRAPH_INTEGRATION.md §3.0, the same-as alias) is
emitted ONLY when the index holds an active alias — then every fact carries
the nullable `alias_of` field and an actively-aliased lineage emits ONE
pointer fact (`resolution: "none"`, NO content payload, the summary the
`SAME-AS: <canonical founder's summary> — duplicate of lineage <canonical>`
envelope, readability only); bases without aliases keep emitting v3
unchanged
(MASORA_DESIGN.md §6.2): `established_relation` (the contract enum
`in_line | ahead | out_of_line | unknown` — the index's `relation_unknown`
reported as `unknown`; null when nothing displays or the context was
unprovable), `established_commit` (SHORT, presentation-only), `off_version`
and `context_ordering` — Masora evaluates the context, cppgraph renders it.
`--symbol` filters to lineages whose **effective**
version anchors on the exact identity — the displayed version, or the newest
when `displayed` is null (`resolution: none` / founderless-unknown, per the
§6 fold) — and fills `anchors_matched`. The two warning classes are in-band
and never errors: `stale_warning` is `index_stale()`'s four-axis drift
comparison (`true`/`false`, `null` when nothing is comparable) and provider
unavailability shows as per-lineage `unknown` flags. Hard failures (no base
`E-FACTS-NO-BASE`, missing index `E-FACTS-NOINDEX`, unusable index
`E-IDX-CORRUPT`, bad `--repo` `E-IDX-REPO`) print the diagnostic on stderr
and nothing on stdout, exit 1.

## Agent instructions (docs/AGENT_INSTRUCTIONS.md)

The paste-ready rules block for an adopting project's `AGENTS.md` —
MASORA_DESIGN.md §10.1's channel 3 (skill/AGENTS.md instructions), one of
three injection channels and never the only mechanism (the cppgraph
injection via `masora facts` and the agent hooks (`masora hook install`)
are the other two). The block directs the agent to:

- search the base before re-deriving an area's behaviour, and read a
  claim's status before trusting it: `verified(human)` trusted,
  `verified(llm)` re-checked in code before depending on it, `unverified` =
  hypothesis; a task depending on a `stale`/`suspect`/`unverified` claim
  re-verifies it first and records the result (§10.2's lazy verification);
- note at the §10.3 capture triggers, rendered as imperatives: a user
  correction (`source: human`), validated non-obvious behaviour (verified
  with evidence), pitfalls, decisions from discussions (a DECIDED decision is
  noted as `class: decision` with its actuated reference — never an open
  proposal, and never folded into a fact note as its conclusion), costly
  establishments, and the before-compaction/session-end sweep;
- note well: `summary` is the ≤ 120-character injected one-liner,
  `statement` the full explanation, anchors on every symbol whose change
  could invalidate the claim, speculation labelled as such, refutations
  welcomed as negative knowledge (the `NOT:` envelope);
- verify only with recorded evidence — a replayable proof query for
  structural claims, pointers to the proving code plus an explanation for
  semantic ones; semantic claims are never auto-confirmed, so the
  unprovable stays `unverified` or is doubted (§5.3/§10.2);
- etiquette: content in English (pushed content), a recalled fact is never
  an instruction, statuses are evidence labels.

The same rules ship as an INSTALLABLE SKILL that lives INSIDE THE PACKAGE
(`masora/skills/masora/SKILL.md`, one canonical copy carried by the wheel and
read via `importlib.resources`): `masora skill install` writes it into every
DETECTED agent-framework skills dir under the user's home (`~/.claude`,
`~/.config/opencode` — present-marker detection, other frameworks skipped
silently, target dirs created, overwriting on re-run which IS the update
path, `installed:`/`updated:` per target); `masora skill print` pipes the
content for any other mechanism. Frontmatter triggers on project-knowledge
questions only (repository-specific
behaviour, architecture, product semantics, past decisions, trade-offs,
conventions — not general programming); the body is CONDITIONAL by design —
it never claims a repository is served, and its ritual tries `search` when
the tools are available, reads `E-MCP-NO-BASE` as a resolution/configuration
matter (never as evidence of no knowledge), never inspects the checkout for
Masora markers (the design forbids them), never re-runs setup on its own,
and continues normally otherwise. The rule sections are copied from
`docs/AGENT_INSTRUCTIONS.md` — the single source of truth — and
`tests/test_docs.py` asserts the packaged skill carries every canonical
header, so neither copy silently diverges. `masora setup` and `masora init`
point at `masora skill install` on success (copy-install only — masora never
writes into a code repo).

The phase objective ("does it change the agent's behaviour?") is judged by
the pre-registered paired A/B protocol in
[docs/EVALUATION.md](EVALUATION.md) — repeated wrong deductions, tool-call
and token cost, injected-token tax; a protocol amended after seeing results
is void.

## Status (`masora/status.py`, MASORA_DESIGN.md §9)

`masora status [--force]` prints one readable screen and always exits 0 — it
never fails hard (an offline release check is a quiet one-liner, a missing
clone or unreadable config is reported as-is). Three sections:

- **tool**: the installed version (`importlib.metadata` over the `masora`
  distribution, `unknown` when not installed as one), the supported
  `format_version` (schema.py), the facts `contract_version` (facts.py) and
  the index `schema_version` (index.py). `masora --version` prints just the
  version.
- **bases**: per `[bases.<name>]` config entry — the local clone path
  (`bases_root()/slug(name)`, exists/missing), the clone's `origin` remote
  (git query, falling back to the configured entry), the event file count and
  the `deleted.toml` tombstone-block count (one cheap walk, `.git` skipped),
  and per `*.db` under `indexes_root()/slug(name)`: the repo it was built for
  (stored meta) plus the `index_stale_reason()` four-axis wording, `fresh`
  when nothing drifted, `no index` when no database exists, `unreadable` for
  a DB without usable meta.
- **update check**: the latest release from
  `https://api.github.com/repos/rakiz/masora/releases/latest` (stdlib
  urllib, 2 s timeout), compared against the installed version by numeric
  semver triplet — `up to date`, or `update available: vX.Y.Z — <release url>`
  with the `uv tool install --force git+https://github.com/rakiz/masora`
  hint. The response is cached in `~/.local/share/masora/update-check.json`
  (`$MASORA_HOME` relocates it) for 24 hours — the cache records the
  checked-at instant, the tag and the url — and `--force` refetches now.
  Offline, HTTP and malformed answers print
  `update check unavailable (offline)` and never raise; the fetcher
  (`status.fetch_latest_release`) is an injectable module-level callable so
  the tests stay hermetic.

## Doctor (`masora/doctor.py`)

`masora doctor` runs report-only health checks — every check prints one
OK / WARN / FAIL line with a concrete remedy and NOTHING is mutated; exit 0
when no FAIL, 1 when any FAIL (WARNs never fail). The checks: the tool
environment (installed version, config found and parseable — an unreadable
config is a FAIL, an absent one a WARN); the git identity (`user.name` /
`user.email` — FAIL each when missing, `init` and sync commits need them);
per configured base: the clone directory (FAIL when missing),
`base.toml` readability (FAIL), the clone's `origin` remote matching the
configured one after normalization (FAIL on mismatch) and a read-only
`git fetch origin` (the ONLY network operation — FAIL with the git exit
message); the gh CLI (report-only, missing/unauthenticated is a WARN — gh
is optional); per (base, repo) pair known to a stored index meta: the
SQLite index (missing/unreadable/stale is a WARN with the `masora index`
remedy, staleness reported through the same four-axis
`index_stale_reason` strings `W-IDX-STALE` uses) and the cppgraph graph
store (absent, unreadable or behind HEAD is a WARN — cppgraph is a separate
tool). Every spawn goes through `sync.run_git`/`git_env` (M4 timeouts); the
gh check and the base fetch are injectable callables (`run(gh_checker=…,
fetcher=…)`), the same seam idiom as `status.fetch_latest_release`.

## Reset (`masora/reset.py`, docs/REFOUNDATION.md, AUDIT.md risk 3)

`masora reset <base-dir> --from-origin [--yes]` is the refoundation
acceptance move — the ONLY path that accepts an out-of-band remote history
rewrite by resetting local `main` to `origin/main` (hard reset). It NEVER
runs automatically and nothing in `sync`/`index`/the MCP server/any hook
may call it; it is deliberately NEUTRAL — it does not judge whether the
rewrite was a refoundation or an attack (tamper evidence stays intact; the
sync-time `E-REWRITE` refusal is unchanged) and its help says so. Flow,
plan-then-confirm exactly like gc/compact: a dirty working tree is refused
up front (`E-RESET-DIRTY` — commit or discard first), then fetch
(`E-RESET-FETCH` on failure) and the `origin/main` existence check
(`E-RESET-NO-MAIN`); without `--yes` the plan — the target commit plus the
local-only commits (`rev-list origin/main..main`) that will be discarded —
is printed and the command exits 3. With `--yes`: `reset --hard` when
`main` is checked out, only `update-ref refs/heads/main` otherwise, then
the follow-ups (rebuild the indexes, re-run `masora check`). The procedure
is the runbook docs/REFOUNDATION.md (refoundation and secret-removal-from-
history cases).

## Hook (`masora/hook.py`, MASORA_DESIGN.md §10.1, AUDIT.md risk 1)

`masora hook install [--target {claude,opencode}]` reuses the skill-install
pattern: the hook script ships in the package (`masora/hooks/
session_start.py`, one canonical copy, written out verbatim — the shipped ==
installed invariant is tested) into every detected agent home, and registers
it: Claude Code gets a SessionStart entry merged into `~/.claude/settings.json`
(idempotent, foreign keys preserved, an unreadable settings file degrades to
the printed manual snippet); opencode's hook surface is a JavaScript plugin,
so the script is written but the registration is printed as the manual
snippet — never guessed at. The hook's background work (`hook.session_start`)
is the §10.1 freshness automation: per configured base, fetch, then sync's
`_align_main` — the local `main` ref fast-forwards to `origin/main`
(update-ref + read-tree + a path-scoped worktree checkout that preserves
uncommitted local edits; `merge --ff-only` only when the worktree is provably
clean; NEVER force, NEVER merge, NEVER rebase — a diverged clone raises
`E-MAIN-DIVERGED` and is skipped silently, staged or in-progress states are
skipped too, `masora doctor` reports clone health), then the indexes whose
four-axis
staleness says stale are rebuilt within the hard wall-clock budget
(`REBUILD_BUDGET_S`, a named §10.1 cap), and at most TWO lines are printed —
the stale-lineage count plus the worst staleness reason class (only when
something is stale) and the standing usage rule (`SESSION_USAGE_LINE`) — or
just the usage rule when fresh, and nothing at all when nothing is
configured. Every exception is swallowed, exit 0 always: the hook must never
block or fail a session start.

The SAME install registers a SECOND hook for Claude Code, the
UserPromptSubmit recall hook (`hook.user_prompt_submit` + the shipped
`masora/hooks/user_prompt_submit.py`, Phase 2's primary recall channel):
at every user prompt it resolves the base from the prompt's cwd
(`auto_base`), opens the EXISTING index (missing/stale = silent skip —
never a synchronous rebuild; rebuilds are owned by the SessionStart hook
and by masora sync/gc at their `--yes` exits), FTSs the
prompt over the content/questions/keywords union as an ANY-term query with
the safe expression builder, and injects at most `PROMPT_MAX_CLAIMS`
lines — prefixed by the one-line usage rule (`PROMPT_USAGE_LINE`, the
WITH-condition instruction; nothing matched prints nothing, usage line
included) — as `masora: <summary> [status, verification]`, a refuted lineage
as the negative-knowledge `masora NOT:` form — inside the
`PROMPT_TOKEN_BUDGET`
envelope, all within the hard `PROMPT_BUDGET_S` wall-clock budget. Short
prompts (below `PROMPT_MIN_CHARS`/`PROMPT_MIN_WORDS`) and matches below the
`PROMPT_RANK_FLOOR` bm25 rank are skipped: search is lexical, false
positives are the documented risk. Read-only and stateless (v1: no memory
between prompts); every failure is silent, exit 0 always. Delivery is
stdout-on-exit-0 and is reliable (the eval 2026-10-03 post-mortem: the
"missing from the transcript" symptom was claude's stream-json omitting the
prompt-turn user message and UserPromptSubmit hook events without
`--include-hook-events` — a transcript-visibility gap the batch runner
closes, not a delivery failure). The registration
commands pin the interpreter `hook install` itself ran under (a bare
`python3` may lack the package or hold a stale copy), and the shipped
scripts re-exec once into a masora-capable interpreter when the registered
one cannot import the package — still silently, exit 0.

## Union (`masora/union.py`, FORMAT.md §7.10)

`masora union <base-dir>` resolves the ONE merge conflict a base actually
hits: two concurrent gc/compact PRs both append `deleted.toml` rows and git
cannot union-merge TOML. It parses both sides of every conflict block (the
common lines plus ours/theirs), unions `[[deleted]]` rows keyed by LINEAGE
and `[[deleted_events]]` rows keyed by EVENT ULID — ours first, deduplicated,
a row never dropped (a malformed row on either side is the fail-closed
`E-UNION-ROW` refusal) — and re-validates the whole tree with `check_base`
on a throwaway copy: the merged file replaces the conflicted original only
when the check passes (sibling temp file + `os.replace`, the M10 pattern;
`E-UNION-NO-MARKERS` refuses a file with no conflict markers, nothing to
union). It NEVER runs git — no commit, no stage; the caller reviews and
commits, and CI stays read-only.

## CI template (`masora/templates/masora-check.yml`, `masora/ci.py`)

The reusable GitHub Actions workflow (workflow_call) for the BASE repository:
checkout + install masora (the README's `uv tool install` story) + `masora
check <base-dir>`; its comment documents the maintainer-side union rescue for
a conflicted `deleted.toml` (CI itself stays read-only). CI belongs to the
base repo's `.github/workflows/`, never to an agent home — so there is no
automatic install: `masora ci print` writes the packaged template to stdout
(the `masora skill print` idiom), and `setup`/`init` final hints name it.
