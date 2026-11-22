# TODO

## Context

AI coding agents re-derive the same project knowledge every session, forget corrections, and re-invent wrong deductions. Masora is a git-backed, append-only knowledge base of claims anchored to code and documentation artifacts, with provenance, a verification lifecycle and self-invalidation; the stable requirements are in SPEC.md, the design brief in MASORA_DESIGN.md.

## Open questions

Settled 2026-09-25 with the design owner — decisions recorded in MASORA_DESIGN.md §12 and reflected in SPEC.md: items 1–5 and 7. Item 6 (`same-as`) shipped in Phase 8; item 8 (co-change mining) remains postponed. Non-blocking refinements from the design review are listed at the end of MASORA_DESIGN.md §12.

### Phase 2.5: sync selection (ordered 2026-10-02)

- [x] `masora sync --only <id…>` / `--exclude <id…>` — publish a SUBSET of the
  pending set: both flags take a LIST of event ULIDs (unique-prefix matching,
  ambiguous prefix refused with the candidates), are mutually exclusive, and
  refuse a selector matching nothing (a typo must neither publish everything
  nor exclude in silence). They filter the pending EVENT ADDITIONS; deletions
  already decided by gc (tombstones + removed files) always ride. Plan mode
  shows the filtered set, the counts and what was excluded.

## Phases

### Phase 3: correctness sweep (AUDIT.md waves 1-2, ordered 2026-10-03)

Guard the invariants, then make the trust labels honest. Suite green across
the wave; commit at the wave boundary, nothing pushed.

- [x] H2 — `sync --push` preserves locally COMMITTED events that the
  selection excluded: today `update-ref` + `reset --hard` drop them
  (reflog-only recovery), breaking the `--exclude` promise for committed
  events. Rebase the local main onto the pushed tree or refuse when main
  carries unselected commits.
- [x] H3 — search hardening: escape/quote the FTS5 MATCH expression
  (`C++`, `a.b`, apostrophes and friends currently raise), bm25 ranking,
  result cap + cap reporting (SPEC.md:16's "every cap is reported").
- [x] Publication gate — deletion detection reads `origin/main` AFTER the
  sync fetch (today: merge-base-relative, a stale local main hides
  published deletions; the live-rollout ticket — absorbed here).
- [x] M10 — atomic event writes: temp file + `os.replace` (a concurrent
  session's check must never see a half-written event, and must never
  unlink its own valid event because of one).
- [x] M9 — gc fetches before judging published-ness (a stale
  remote-tracking ref resurrects tombstoned lineages at PR merge), and a
  tombstoned lineage no longer hard-fails every writer's check when
  another writer appends to it (surface + instruct, don't brick).
- [x] M5 — secret scan covers `name`, `unanchored_reason` and
  `proof_query.args`/`expect`.
- [x] H1 (honesty step) — a structural claim's `verified` states explicitly
  "proof not replayed" (flag/status), and SPEC.md:16's replay promise is
  amended to the honest two-step (mark now, real replay scoped to the
  cppgraph integration later). W-REPLAY keeps covering standalone check.
- [x] H4 — `source: human` is not writable from the MCP surface (local CLI
  with interactive confirmation only) — the trust label must not be
  forgeable by a prompt-injected agent.
- [x] Contract amendments: FORMAT.md §4 `lines` — document the real cap and
  drop the "feeds the off-version guard's evidence" overclaim (nothing
  reads the stamp); capture a FIXED ref set (HEAD upstream + default
  branch), not first-16-lexicographic. SPEC.md:20 — v1 anchors are
  `code` only. M1 — an unavailable graph stores its observed
  source_commit in a separate meta key (the staleness axis must NOT hide
  the "graph became usable later" case; `stored.get` is the WRONG fix).
- [x] M11 — the ULID wall-clock is the fold's logical clock: document the
  multi-writer skew policy loudly (warning + ordering caveat), defer any
  mechanism.

### Phase 4: robustness/perf sweep (AUDIT.md wave 3)

- [x] M2 — memoize anchor fingerprints per `(provider, identity)` per
  build (double hashing today).
- [x] M3 — shared parse pass in the write path (O(n) per write, not 2-4
  full parses).
- [x] M4 — `timeout=` + `GIT_TERMINAL_PROMPT=0` on every `subprocess.run`
  (a hung git blocks sync; an MCP call can spend the whole probe budget).
- [x] M6 — close the cppgraph sqlite handle in explain.
- [x] M7 — deep-YAML `RecursionError` → `E-YAML` diagnostic, not a
  traceback.
- [x] M8 — index identity hashes the base path (basename-only collision).
- [x] LOW sweep — fold docstring convergence overpromise; `gh` JSON
  traceback; missing-git-binary → diagnostic not `FileNotFoundError`;
  atomic `deleted.toml` append; `auto_base` refuses a matched-but-
  malformed mapping (wrong-base write risk); MCP index reuse when keyed
  differently; stdio UTF-8 reconfigure; `explain` on an event ULID
  resolves to the lineage or refuses; `setup` clone `--` guard; config
  regeneration keeps comments; unique `.building` tmp per build;
  `proof_query` float args round-trip.

### Phase 5: evaluation (AUDIT.md wave 4)

- [x] Run the pre-registered agent-graded evaluation (below) — ONLY after
  Phase 3's search hardening; it is the go/no-go evidence for the project.
  RUN 2026-10-03: **VOID, no verdict stands** — the WITH mechanism never
  fired in 80 runs (0 injections, 0 masora tool calls), so the run did not
  exercise the mechanism it was meant to grade; per the EVALUATION.md
  amendment (2026-10-04, recorded before the next run) all numbers scored
  under the pre-amendment rule are DISCARDED — the local sheet
  (~/.local/share/masora/eval-2026-10-03/SHEET.md, off this repo — private
  base content) keeps them as instrument history only. The run still
  caught, and drove the deployment of, the dead cppgraph injection channel
  (installed 0.4.5 rejected facts contract v2; the fix existed in cppgraph
  0.4.8). Next action: re-run the full batch under the amended protocol —
  that run computes THE go/no-go verdict. RE-RUN 2026-11-22 (the rc1 batch,
  opencode container harness — docs/EVALUATION.md amendments 2026-11-21/22):
  40/40 runs, panel grading (sonnet + gpt-5-codex, blind, max-of-two):
  WRONG DEDUCTIONS WITH 7 vs WITHOUT 9 (the order holds under every
  aggregation); COST $0.50 vs $0.33 (+54% — investigation depth, the
  injections negligible). The pre-registered conjunction rule reads FAIL;
  the owner consigned BOTH readings (2026-11-22): the quality result holds
  even on a frozen snapshot, the compounding value (an error discovered
  once is recorded, never recurs) is outside a one-shot paired protocol by
  construction; the cost is partly base-enrichment work. The go/no-go
  question itself is overtaken by the daily deployment; the actionable
  outcome is the injection-slimming iteration (§7: shrink the injection),
  a normal product task, not a make-or-break.

### Phase 6: team life (AUDIT.md wave 5)

- [x] Freshness automation: SessionStart hook (background pull + re-index +
  one-line stale summary; silent failure; §10.1 caps).
- [x] Multi-writer kit: per-author pending branch (`masora/<author>`),
  tombstone-union tooling for concurrent gc PRs, reusable CI action
  running `masora check` on base PRs, `unrefute` MCP tool.
- [x] `masora doctor` (clone health, git identity, gh auth, graph store,
  config) + the refoundation runbook (explicit-confirm `reset
  --from-origin`; NEVER automatic — tamper evidence stays intact).
- [ ] Deferred until ×10 base scale: probe-budget scaling (commit-graph
  ancestry or recency-first with an old-lineage floor). The other two
  items of this block (structural replay, `history`/`recheck`) were
  UN-DEFERRED 2026-10-08 (owner) → Phase 8.

### Phase 8: verification loop closure (owner-un-deferred 2026-10-08)

Rationale (owner): `verified` without a mechanically replayed proof has
little value — the author validating their own claim is not proof. Replay
costs once and runs at every use; deferring it grows the waste. Design:
`docs/DESIGN-replay-recheck-same-as.md` (3 review rounds, owner-settled
open questions recorded in its §6).

- [x] Wave 1 — replay provider + MCP `verify` integration (structural
  proof replayed at verify; definitive mismatch refuses with
  `E-MCP-REPLAY`; unavailable/unsupported keeps the honest two-step).
  → DONE 2026-10-08 (commit 0dfccfa).
- [x] Wave 2 — check-side replay pass (`--repo`/`--replay`/`--no-replay`,
  after `check_base`, warning-only mismatch `W-REPLAY-MISMATCH`; sync
  never replays; `W-REPLAY` re-scoped to genuine unavailability).
  → DONE 2026-10-08 (commit f5a76a3).
- [x] Wave 3 — `history` MCP tool + CLI wrapper (exhaustive lineage chain).
  → DONE 2026-10-08 (commit 6747cab).
- [x] Wave 4 — `recheck` MCP tool (guided re-verification; refuse on drift
  `E-MCP-DRIFT`; never auto-doubt). → DONE 2026-10-09 (commit 1180413).
- [x] Wave 5 — `same-as` dedup event (prerequisite MET 2026-10-09: the
  cppgraph facts-v4 reader is released and verified against the contract;
  index schema bump rides the wave; aliased lineages hidden from search
  with an omitted count, reachable on explicit demand).
  → DONE 2026-10-09 (owner settled the mode-uniform search hiding the same
  day).

### Phase 7: recall hygiene (owner-seeded 2026-10-06)

- [x] Keywords nudge in `explain`: `keywords` stays OPTIONAL (FORMAT.md §4 —
  validity, not optimality; the no-fill design ruling stands), but `explain`
  renders, for a claim with none, the factual line
  `keywords: none (optional — add alternate vocabulary via a new claim
  version if this claim would benefit from it)` — so backfill happens
  continuously by the agents already touching the claim (a new claim
  version), instead of a bulk pass. DECIDED 2026-10-06 (owner): the nudge
  lives in `explain` ONLY (not search hits — token noise on every hit, the
  eval's +0.84% lesson); no `check` warning for now (revisit if the rollout
  stats show the nudge is not enough). Motivation: a keywords-less claim is
  valid but potentially unfindable via FTS.
- [x] Hint dedup in the UserPromptSubmit hook: the hook re-injects its hint
  on EVERY turn (~100 tokens × N turns, the eval's +0.84%). The hook is
  stateless per invocation but receives `session_id` in its stdin JSON:
  keep a per-session state file (~/.local/share/masora/, hash of the last
  injected hint) — inject on the session's first prompt and when the hint
  CONTENT changed (fresh pull, new stale lineages), emit nothing otherwise.
  Surface: masora/hook.py + tests; §10.1 caps unchanged.
- [x] Symbol-addressed search fallback: `masora search` finds claims by an
  anchored symbol's name WITHOUT cppgraph (the anchors table already sits
  in the index; today FTS covers content + questions + keywords only).
  DECIDED 2026-10-06 (owner): explicit syntax first (`--symbol <name>` /
  `sym:<name>` — predictable, zero false positives), heuristic auto-detection
  only if the need shows up. CLI + MCP, tests; cppgraph stays the primary
  channel — this covers machines without the graph (the rollout machines).

(The merge-base-relative deletion-detection bug ticket that lived here is
absorbed into Phase 3.)

### Phase 9: rollout feedback — mutating the existing (two session reports, 2026-11-20)

Rationale: two independent rollout sessions (consistency-points, masora-mdb
audit) converge on the same two friction clusters — MUTATING existing
knowledge (amend, re-anchor, rewording: the 8-notes + 7-gc + tombstones
dance) and environment sync (PATH, stale main, stale FTS index). The
recall → write → audit loop itself is validated by both (the base corrected
the agent at audit; the fail-closed refusals credited every time).

- [x] W1 — `note` gains a `lineage` parameter → a new claim VERSION of that
  lineage (v2+, `id != lineage`, mandatory `reason` — the FORMAT already
  supports it, FORMAT.md §5.1; only the MCP surface was missing). Honors the
  E-MCP-DRIFT promise ("write a new claim version instead"); subsumes
  re-anchor (a v2 carries fresh anchors), rewording past the normative
  linter, keywords backfill. A new version resets the claim to `unverified`
  (re-verify is the existing trust path). Docs answer the "some lineages
  have 2 versions — how?" question (AGENT_INSTRUCTIONS + skill).
  → DONE 2026-11-20 (design ×2 rounds + 2 independent design reviews,
  impl + 2 review rounds): full record in CHANGELOG [Unreleased]. Settled in
  design: fields not restated INHERIT from the displayed version (class,
  layer-2 block, evidence, questions, keywords — silent demotion of
  layer-2/decision lineages was the design review's MAJOR catch);
  `proof_query` never inherited; anchors full replacement; dedicated
  resolver, no displayed-version requirement (fully-refuted lineages
  amend); resolution before the anchor pass; active `same-as` alias refuses
  (`E-MCP-ALIASED`), dangling does not; founder mode byte-identical.
- [x] W2 — environment sync: clone auto-alignment (`fetch` + `ff-only`
  before ANY gc/sync mutation; refuse with a diagnostic naming the remedy
  when ff is impossible — today the E-TOMBSTONED deadlock on a stale main
  needed manual git surgery); E-MCP-GRAPH split into distinct codes
  (provider binary absent vs graph behind HEAD vs store absent — one code,
  two causes, two remedies today); index rebuild or explicit suggestion
  after sync (the FTS orphan: "no results" for an existing claim, the
  SessionStart hook misses intra-session changes).
  → DONE 2026-11-21 (design ×3 rounds + 2 reviews with real git
  experiments; impl + 2 review rounds): full record in CHANGELOG
  [Unreleased]. The design reviews caught that the naive `merge --ff-only`
  RESURRECTS gc-collected events and is refused in the exact target
  scenario — the shipped fix is the decomposed ref-first fast-forward plus
  the merge-base-independent lineage-aware merged-tree drop (the actual
  deadlock killer); E-MCP-GRAPH retired for E-GRAPH-PROVIDER/STALE/ABSENT;
  index rebuild at the mutation source on the staleness predicate.
- [x] W3 — duplicate candidates at write: before a note commits, a pre-write
  sweep surfaces near-matching lineages in the did-you-mean style of
  resolve_anchors ("this statement may overlap lineage 01M3Z9K8…"). The
  most costly mismatch reported: search-before-write missed an existing
  claim written in different vocabulary.
  → DONE 2026-11-21 (design + review + impl + 2 review rounds): full record
  in CHANGELOG [Unreleased]. Settled: non-blocking (W-DUP-CANDIDATES +
  ≤3 candidate lines AFTER the W1 closing notes — the write proceeds,
  duplicate-ness is a judgment); local scan over the shared pre-write parse
  (CheckResult.records), index never opened; corpus = the envelope's
  DISPLAYED version, canonical-only; jaccard + keyword/question bridge +
  anchor-overlap bonus, floor 0.30, cap 3, anchor-only cap 1 (hub
  containment); mode-correct remedies (founder gc/amend/same-as;
  amendment: already written and unpublished — do not run sync); a
  sync-time duplicate gate deferred (not E-SYNC-STACKED's job — that is
  the stacking audit).
- [x] W4 — ergonomics sweep: `list_stale` filterable (by status, by zone) +
  a full CLI variant (the MCP list truncates); normative-warning scoping
  (own lineages / filter mode — today W-CLAIM-NORMATIVE on others' claims
  trains agents to ignore warnings, including W-GC-ACTIVE) + quote
  awareness (a "should" inside a verbatim quote must not fire); the
  E-TOMBSTONED course names its remedy.
  → DONE 2026-11-21 (design + review + impl + 2 review rounds; owner
  ruling: the backtick exemption SHIPS with a FORMAT.md §5.1 amendment):
  full record in CHANGELOG [Unreleased]. Settled: flag = row predicate
  within the listed population (never widens; degraded overlaps both
  lists); zone = the new index `home` column (founder's parent as
  recorded, filter-only); NO default cap (explicit limit + reported
  omission); shared MCP/CLI renderer + the new `masora list-stale` CLI
  (auto-build, rebuild-on-mismatch — newer schema refuses with the
  outdated-binary hint, no ping-pong); backtick exemption = matched pairs
  blanked (unpaired tail still fires); W-WRITE-SCOPED display scoping at
  the MCP write surface (check/sync/gc untouched); E-TOMBSTONED remedies
  verified + pinned (done by W2). The TODO premise "the MCP list
  truncates" was wrong (no server-side cap existed) — the CLI's
  motivation is client-side truncation + the full off-MCP surface.

Out of scope (deferred 2026-11-20, owner): statement line-pointer drift
warnings at recheck (heuristic statement parsing, fragile; guided recheck
covers the main case); atomic multi-claim note (transport comfort only,
one report of two; must not blur the one-claim-one-fact rule).

## Phases archive

### Phase 1: v0 core

Objective:

A minimal end-to-end core, enough to see whether Masora changes agent behaviour (MASORA_DESIGN.md §13).

Tasks:

- [x] Pre-flight: check name availability — `pip index versions masora`, GitHub, npm (§3). Kept: **masora** (PyPI free; npm empty 2020 placeholder; GitHub username taken, irrelevant).
- [x] `masora setup --base <url>`: writes `~/.config/masora/config.toml` from the base's own `base.toml` (+ first-run init). → `masora/setup.py`, `masora/config.py` (remote normalization, `MASORA_HOME`), sub-directory bases via `#<path>` (partial clone + sparse checkout).
- [x] Claim/verify/doubt/undoubt/refute/unrefute `.md` format + layout of §7 (month-bucketed lineage dirs). → **FORMAT.md**, frozen after the full audit chain (commit 6162bbc).
- [x] Decide the frontmatter schema (Q5) — settled 2026-09-25, see MASORA_DESIGN.md §12.5 (mandatory `summary:`, explicit `unanchored:`, neighbour snapshot, `.verify` events).
- [x] `masora check`: validates event schema and append-only history (local command; run by `sync`). → `masora/` package, standalone whole-tree mode, 190 tests, fold proven by brute force (commit 3869b49); append-only diff vs merge-base lands with `sync` (§7.9).
- [x] `masora sync`: runs `masora check`, batches local events into one branch + PR to the shared base.
- [x] Documentation: human-readable README (what/why, the Masoretes story, event lifecycle write→check→sync→PR→merge→recall, quick start) + troubleshooting table for every `E-*`/`W-*` diagnostic code (cause + remedy, generated from `masora/diagnostics.py` so it cannot diverge) + `AGENTS.md` for AI sessions pointing at the canonical contracts (FORMAT.md, SPEC.md) instead of re-deriving from code. → README.md, docs/ARCHITECTURE.md, docs/TROUBLESHOOTING.md (33-code table), AGENTS.md, tests/test_docs.py two-way sync guard.
- [x] `masora gc`: deletes whole lineages on explicit, confirmed request (`--lineage`); no auto-suggestions in v1. → `masora/gc.py` (plan-then-confirm: plan exits 3, `--yes` executes; pre/post `masora check`; tombstone appended to `deleted.toml`, event files removed; `sync` accepts tombstoned whole-lineage deletions and applies them to the merged tree).
- [x] SQLite index + resolution algorithm of §6.2 + FTS. → `masora/index.py` (full-rebuild SQLite+WAL DB at `<masora_home>/indexes/<base-slug>/<repo-slug>-<hash>.db`, FTS5, tombstone exclusion, base-HEAD staleness) + `masora/resolve.py` (pure §6.2 status tuple over `masora/fold.py`, injectable provider registries, `suspect` per §12.4) + CLI `index`/`search` (E-IDX-*/W-IDX-* diagnostics); `code` anchors report `unknown` until the cppgraph provider.
- [x] MCP tools: `note`, `verify`, `doubt`, `undoubt`, `refute`, `search`, `list_stale`. → `masora/mcp.py` (hand-rolled MCP stdio server: newline-delimited JSON-RPC 2.0, protocol version pinned `2025-06-18` and negotiated the standard way — the initialize result always carries it, `initialize`/`notifications/initialized`/`tools/list`/`tools/call` only, parse-error resilience with W-MCP-PROTO) + `masora/write.py` (one event-writing path: base resolution explicit `base` param → mapping match → `default_base` → `E-MCP-NO-BASE`, shared `check_base` pre-check + post-write `check_base` with unlink-on-failure atomicity, write-time anchor resolution + fingerprints + snapshots via `masora/cppgraph.py`, canonical block-style emission with control-char escaping, `E-MCP-GRAPH` behind-HEAD refusal per §5.2, verify drift refusal `E-MCP-DRIFT` per §7.7; lineage ids ride the fold to the displayed version; `search`/`list_stale` auto-build a missing index, surface `W-IDX-STALE` without rebuilding).
- [x] Write path rejects credential-shaped content. → The shared write path (`masora/write.py`, single pipeline → covers all MCP write tools and future CLI writes) scans `summary`/`statement`/`reason`/`evidence` for HIGH-CONFIDENCE shapes only — PEM private-key blocks, AWS `AKIA…` ids, token prefixes (`ghp_`, `github_pat_`, `sk-`, `xoxb/bp/app`), and `password=`/`token=`/`secret=`-style assignments with 20+ char mixed-class values — and refuses with `E-WRITE-SECRET`, nothing written (FORMAT.md §6). Discussing passwords passes (deterministic regexes, no dependency; documented in docs/TROUBLESHOOTING.md).
- [x] Code anchor provider via cppgraph with per-symbol definition fingerprint.
- [x] Edge-set fingerprint per symbol (hash of outgoing edges) — input to the settled `suspect` rule (§12.4).
- [x] Neighbour snapshot (per-anchor snapshot: each anchor's own edge-set hash plus its direct neighbours, identity → edge-set hash) recorded at write time and in `.verify` events — baseline for `suspect` comparison. (Provider-side computation: `masora/cppgraph.py` answers both for the index; the write path records at write/verify time.)
- [x] `masora compact <base-dir>`: compress every lineage to its minimal live
  witness set — the event files still contributing to the lineage's current §6
  fold state — dropping pure history (superseded versions, undone events,
  inactive verifies) while losing nothing observable; same ULIDs kept for
  surviving files (byte-identical, merge-safe). Plan-then-confirm like gc
  (plan exits 3, `--yes` executes); per-lineage fold-equality proof refuses
  diverging lineages fail-closed (`E-COMPACT-DIVERGE`); dropped events known
  to the shared repo (present on `origin/main` or the sync merge-base) are
  tombstoned per-event, unpublished events are dropped silently. →
  `masora/compact.py`, `[[deleted_events]]` tombstone table (FORMAT.md §7.10),
  sync acceptance of tombstoned per-event deletions, tests/test_compact.py.
- [x] `masora compact <base-dir> --rehome`: layout migration without history
  compression — rename every lineage directory to its canonical
  `YYYY-MM/<slug>-<lineage>` form (founder's month; an existing slug is kept
  verbatim, only bare `<lineage>` dirs get one prepended) and merge split
  month buckets into that one home, moving files (same ULIDs, same bytes),
  never deleting; combined with compaction the dropped events follow the
  compact tombstone rules and the survivors land in the canonical home. →
  `masora/compact.py` (`RehomePlan`, `_rehome_plan` over the surviving
  records, `_execute_rehome` with gc's prune helper; plan exits 3 without
  `--yes`; pre/post `check_base` green; already-canonical and founderless
  lineages untouched — a second run is a no-op), `masora/cli.py` `--rehome`
  flag, tests/test_compact.py (8 rehome tests).
- [x] `masora status` sub-directory-base fix (v0.2.1): status resolved the
  indexes directory from the CONFIG KEY while index/facts/MCP route through
  `index_db_path` (base-dir basename) — any sub-directory base showed "no
  index" forever; the base dir itself was joined by hand instead of via
  `write.base_dir_for_name`. → `masora/index.py:index_dir_for()` (one source
  of truth, `index_db_path` uses it), `masora/status.py` (base dir via
  `base_dir_for_name`, indexes listed under `index_dir_for(base_dir)`),
  tests/test_status.py regression, pyproject 0.2.1.
- [x] `masora status [--force]`: one readable screen, exit 0 always — tool
  versions (installed version, supported format_version, facts
  contract_version, index schema_version), the configured bases (clone path
  with exists/missing, the clone's origin remote, event + tombstone counts,
  per index DB the repo mapping and the four-axis staleness reason or "no
  index"), and the cached release check (GitHub releases API, 24 h TTL in
  `$MASORA_HOME/update-check.json`, `--force` refetch, offline is a quiet
  one-liner, injectable fetcher); `--version` on the root parser. →
  `masora/status.py`, `masora/config.py:update_check_path()`,
  `masora/cli.py`, tests/test_status.py.
- [x] Injection of known facts into cppgraph responses (requires changes in the separate cppgraph repo). → shipped in the cppgraph repo (v0.4.5): opt-in CPPGRAPH_MASORA injection on explain/who_calls/what_it_calls, MCP `masora` field + CLI lines, rendering per the pinned §6 trust matrix (docs/CPPGRAPH_INTEGRATION.md is the contract).
- [x] `masora facts --repo [--symbol]`: versioned JSON contract for the cppgraph injection (docs/CPPGRAPH_INTEGRATION.md). → `masora/facts.py` (strictly read-only: base resolved via the config mappings/default_base for `--repo`, existing index read and never built — missing/unusable = exit 1 with `E-FACTS-NOINDEX`/`E-IDX-CORRUPT` on stderr, nothing on stdout; one compact JSON document `{contract_version, repo_head, graph_commit, stale_warning, facts[]}`; `--symbol` matches the displayed version's anchors verbatim, or the newest version for `resolution: none`/founderless lineages where `displayed` is null; `stale_warning` = the `index_stale()` four-axis drift comparison (base HEAD, code HEAD, graph indexed commit, filesystem freshness — see the freshness item below), `null` when nothing is comparable; the two warning classes stay in-band and never error).
- [x] Injections emitted as evidence envelopes (validity, anchor, provenance). → The `masora facts` contract (contract_version 1, docs/CPPGRAPH_INTEGRATION.md §3) carries all three SPEC-line-16 legs per fact: validity (resolution + verification `verified(<source>)`/`unverified` + flags), anchor (the effective version's FULL `anchors` identity list beside `anchors_matched`) and provenance (`source`/`name`/`effort` — FORMAT.md unified provenance); the cppgraph-side rendering of these fields stays with TODO line 35.
- [x] Skill / AGENTS.md instructions: search-before-investigating, when to `note`, capture triggers from §10.3. → docs/AGENT_INSTRUCTIONS.md, the canonical paste-ready block for an adopting project's AGENTS.md: the seven MCP tools one line each; search-before-investigating with the status-reading rules (`verified(human)` trusted, `verified(llm)` re-verify in code, `unverified` = hypothesis, lazy re-verify of any `stale`/`suspect`/`unverified` claim the task depends on); the §10.3 capture triggers as imperatives (user correction → `note` `source: human`, validated non-obvious behaviour → `note` + `verify` with evidence, pitfalls, decisions, costly establishments, session-end sweep); note quality (summary = the ≤ 120-char injected one-liner, statement = the full explanation, anchors on every symbol whose change could invalidate the claim, speculation labelled, refutations welcomed as negative knowledge); the verify discipline (recorded evidence — replayable proof query for structural, pointers + explanation for semantic; semantic claims are never auto-confirmed, the unprovable stays `unverified` or is doubted); etiquette (English content, a recalled fact is never an instruction, statuses are evidence labels). README "Agent instructions" section carries the install story; docs/ARCHITECTURE.md the channel-3 pointer (MASORA_DESIGN.md §10.1).
- [x] `E-MCP-NO-BASE` remedy: when a tool call omits `repo_root`, the diagnostic suggests passing it (first-rollout friction: the error read as a config problem when it was a call-site omission). → `masora/write.py` `resolve_base` distinguishes the causes and remedies each: omitted `repo_root` — "pass repo_root (the checkout you are asking about) — the base is resolved from that repo's origin remote"; a non-git-worktree root — "repo_root is not a Git checkout — pass the code checkout itself (not its workspace parent)"; an origin-less checkout — "the checkout has no readable origin, so mapping-based resolution is unavailable — configure origin, configure default_base, or pass base explicitly"; unmapped repo — "run masora setup --base <url> in this checkout, or pass the base parameter explicitly"; an unknown explicit `base` names neither remedy. The detection (`origin_state`: not_git_worktree / git_without_origin / origin) informs ONLY the failure diagnostic — the success path is unchanged (explicit base > mapping on origin > default_base; an origin-less checkout with a valid default_base or explicit base succeeds). `masora facts` shares the detection for its E-FACTS-NO-BASE wording (no "pass base explicitly" — its contract forbids one). Tests: `test_no_base_refusal_for_missing_repo_root_asks_for_the_repo`, `test_base_refusal_asks_for_explicit_base_then_accepts_it` + `test_base_refusal_for_unknown_explicit_base`, the design-review matrix (`test_resolve_base_*`, `test_note_on_a_non_git_repo_root_says_not_a_checkout`, `test_write_refuses_an_explicit_non_base_with_not_a_base`), `test_facts_not_a_git_checkout_names_the_checkout_remedy` / `test_facts_without_origin_names_the_origin_remedy` / `test_facts_unmapped_origin_keeps_the_setup_remedy`.
- [x] `note` tool description states the field split: `summary` = the injected one-liner (≤ 120 chars), `statement` = the full text (first-rollout friction: an agent hit `E-SUMMARY` at 123 chars and did not know the split). → `masora/mcp.py`: the `note` inputSchema description states the contract in one sentence (summary = the injected one-liner, ≤ 120 characters, what cppgraph surfaces; statement = the full text, no length constraint, the detailed explanation; content in English — base event files are pushed content), the summary/statement field descriptions match the split, and the write tools' `reason`/`evidence` descriptions carry the language expectation. Test: `test_note_schema_states_the_summary_statement_split` (`tests/test_mcp.py`).
- [x] Readable sync PR: `masora sync` renders the PR title and body in plain English — one line per pending event with the lineage slug, the RESOLVED target and summary for non-claim events (today they render "(no summary)"), the reason for doubt/refute, and the writer provenance (first-rollout friction: a pending diff of ULID-named YAML files is hard to review). → `masora/sync.py` (`_pr_body`/`_pr_title`: title mirrors the per-kind counts, `EventFile` gained `targets`/`source`/`name`/`reason`/`evidence_count` so the diff resolves targets along the `targets` chain; reason truncated to 80 characters), `tests/test_sync.py` (5 new tests).
- [x] Human-named lineage directories: one directory per lineage, `<slug>-<lineage-ULID>` (stable slug derived from the founder's summary, treated as an immutable historical label), ALL events of the lineage join that single directory — extensions look up the existing lineage directory instead of re-bucketing by the current month (kills the month-splitting of one story; layout is convention-only in FORMAT.md §1, wording to update). → `masora/write.py` (`lineage_slug` — lowercase ASCII `[a-z0-9-]`, ≤ 24 chars, word-boundary trimmed; `event_relpath(data, base_dir)` — founder creates `YYYY-MM/<slug>-<lineage>/` in its month, extensions join the lineage's existing directory found by ULID suffix verbatim, legacy splits resolve to the founder-holding directory else sorted-first, never a third dir), FORMAT.md §1 + MASORA_DESIGN §7 + docs/ARCHITECTURE.md wording, `tests/test_write.py` (new, 13 tests) + `test_mcp.py`.
- [x] Slug derivation replaced by the owner-validated `slugify_summary`
  (supersedes the stop-word skip, which never shipped): camelCase and
  acronym runs split at case boundaries (`changeStreamSplitLargeEvent` →
  `change-stream-split-large-event…`, `XMLParser` → `xml-parser`), leading
  article stripped, word-boundary cut under 30 chars, no-alphanumeric
  summaries fall back to `lineage`; validated byte-identical on the
  92-lineage production base already migrated on disk. →
  `masora/write.py` (`slugify_summary`, used by `event_relpath`),
  `masora/compact.py` `_rehome_plan` (bare homes derive, existing slugs kept
  verbatim), `masora/sync.py` `_lineage_label` (PR display), FORMAT.md §1,
  docs/ARCHITECTURE.md, tests/test_write.py.
- [x] Base gate: every base-dir-taking command (`check`, `gc`, `compact`, `index`, `search`) refuses up front when `base.toml` is absent at the passed root — new diagnostic `E-NOT-A-BASE` with a smart remedy naming the base configured for the current repo's remote, if one resolves (rollout lesson: an agent passed the checkout root instead of the base directory; gc then wrote tombstones one level too high and the check error read as "invalid file" instead of "not a base"). → `masora/checker.py` gate (one gate for every consumer: CLI, write-path pre/post checks, compact/gc), `masora/cli.py` dispatch (`_base_gate` + `_configured_base_hint` via `write.auto_base`), `masora/diagnostics.py` + docs/TROUBLESHOOTING.md, FORMAT.md §1/§7, docs/ARCHITECTURE.md, `tests/test_base_gate.py` (10 tests).
- [x] Index freshness on uncommitted writes (rollout friction: a `note` wrote an event file but the SQLite index stayed frozen — `masora facts`/`search` silently missed the just-written claim, because the staleness axes compare git HEADs and an uncommitted write moves none). → `masora/index.py`: `index_stale()` gained a FOURTH axis — filesystem freshness: the build moment (`built_at` in the index meta, UTC ISO) against the newest mtime across the base tree's event `*.md` + `deleted.toml` (one cheap walk per read, no caching, ~2 s tolerance); fires with reason "events written since the index build (uncommitted or unsynced writes move no git HEAD)" — the reason text flows into the `W-IDX-STALE` message (CLI + MCP `search`), `masora facts` keeps the bare `stale_warning` boolean (no contract shape change); a rebuild makes the index fresh again. Tests: `test_uncommitted_write_fires_freshness_axis`, `test_freshness_tolerance_respected`, `test_freshness_axis_ignores_non_event_files_but_walks_deleted_toml` (test_index.py), `test_facts_stale_warning_true_after_uncommitted_note` (test_facts.py), `test_search_freshness_axis_catches_uncommitted_note` (test_mcp.py).
- [x] `masora init` — base bootstrap command (git init + `base.toml` scaffold + first commit): today the first base is hand-made inside the shared repo; friction observed during the first rollout. → `masora/init.py` + CLI subcommand — `masora init [<base-dir>|--here] --name <name> [--code-remote <url>]… [--force]`: refuses an unusable target (non-empty without `--force`, an existing `base.toml` even forced — `E-INIT-TARGET`), writes `base.toml` in the exact shape `setup` reads (remotes normalized + deduplicated via `config.normalize_remote`), gates the fresh tree through `check_base` before the first commit "masora init: base <name>" (`E-INIT-CHECK`; `E-INIT-WRITE`, `E-INIT-GIT` — e.g. a missing git identity — `E-INIT-ARG`), every git spawn through `sync.git_env()`, prints the exact next command `masora setup --base <path>` (publishing to a shared repo is the user's git work). tests/test_init.py (11 tests); README quick start, docs/ARCHITECTURE.md Init section, docs/TROUBLESHOOTING.md (5 `E-INIT-*` codes, two-way guarded).
- [x] The optional `questions` field on claims (design-review ruling): 1–5
  non-empty single-line reader queries a claim answers (specific, never
  generic; exact duplicates rejected), claim-only, additive-optional
  (format_version stays 1), no fold/anchor/lineage semantics; the secret
  scan covers the items; `note` accepts + persists the field; the index
  carries a PER-QUESTION FTS table (schema v3 — disposable rebuild) and
  search unions content hits with question hits, surfacing the matched
  question per hit; the facts contract is untouched. → `masora/schema.py`
  (`E-QUESTIONS`), `masora/write.py`, `masora/mcp.py`, `masora/index.py`
  (`SearchHit.matched_questions`), `masora/cli.py`, FORMAT.md §4,
  docs/AGENT_INSTRUCTIONS.md, docs/ARCHITECTURE.md, README,
  docs/TROUBLESHOOTING.md, tests (schema/mcp/index/facts).
- [x] The masora skill (design review): docs/skills/masora/SKILL.md — the
  installable form of the canonical agent instructions. Frontmatter triggers
  on PROJECT-KNOWLEDGE questions only (repository-specific behaviour,
  architecture, product semantics, past decisions, trade-offs, conventions —
  not general programming); the body is conditional by design: never claims
  a repo is served; the ritual tries `search` when available, reads
  E-MCP-NO-BASE as a resolution/config matter (never as evidence of no
  knowledge), never inspects the checkout for masora markers, never re-runs
  setup, continues normally; then the canonical rules (search before
  investigating, status reading, when to note, note quality incl. questions,
  verify discipline, etiquette). A doc-sync test asserts the skill carries
  every AGENT_INSTRUCTIONS.md header (single source of truth). setup/init
  print the install hint (copy — masora never writes into a code repo);
  README offers both routes. → docs/skills/masora/SKILL.md,
  tests/test_docs.py, tests/test_setup.py, tests/test_init.py,
  masora/setup.py, masora/init.py, README, docs/ARCHITECTURE.md.
- [x] Graph-first anchor discipline (rollout lesson: an agent delegated
  note-research to sub-agents with rg-as-entry-point briefs — the sub-agents
  followed the imposed method, never the graph; cppgraph IS the
  symbol-discovery tool and it sat unused). The "How to note well" rules:
  locate symbols with the code graph (cppgraph `find`/`explain`), never by
  text-grep guessing — exact identities or name fragments,
  ambiguous/not_found returns candidates; verify structure/behaviour claims
  against the graph before writing; when delegating research, hand the
  graph entry points IN THE BRIEF. The `note` inputSchema description
  carries the same sentence. → docs/AGENT_INSTRUCTIONS.md,
  docs/skills/masora/SKILL.md (the copies track), masora/mcp.py,
  tests/test_docs.py, tests/test_mcp.py.
- [x] Atomic-claims authoring guidance (the owner's rule: one claim = one
  verifiable fact — a big block is refused as a whole when one detail fails
  verification; split so validation, staleness and refutation work at the
  grain of the fact). The "How to note well" imperative + the skill's copied
  section + the `note` inputSchema clause ("prefer atomic claims — split
  multi-part knowledge into several notes"). → docs/AGENT_INSTRUCTIONS.md,
  docs/skills/masora/SKILL.md, masora/mcp.py, tests/test_docs.py,
  tests/test_mcp.py.
- [x] The "Completeness check" section (docs/AGENT_INSTRUCTIONS.md + the
  skill's copy, after "How to note well"): the two-part checklist — the
  tool-enforced half (format_version, provenance, summary ≤ 120, anchors
  via graph or explicit unanchored + reason, credential refusal,
  duplicate-questions rejection) and the authoring half the tools cannot
  judge (self-contained summary, statement with context/mechanism/pointers,
  EVERY invalidating symbol anchored, the 1–5 questions, one claim = one
  fact) — closing line: a note missing an authoring-side item is not done —
  finish it or split it. The header-sync guard covers the new section
  automatically; the closing line pinned in both files by test. →
  docs/AGENT_INSTRUCTIONS.md, docs/skills/masora/SKILL.md,
  tests/test_docs.py.
- [x] The evidence ritual before compacting (rollout evidence): compaction
  keeps the live state and may drop superseded verifies — when a base's
  verifies carry replayable evidence you may need later, FIRST write a
  terminal verify per lineage whose evidence is self-contained (report the
  replayable bullets); compact keeps the live state, not the archives.
  Documented as "Before compacting" in the agent instructions + the skill;
  a `compact --preserve-evidence` option stays the candidate if the need
  recurs. → docs/AGENT_INSTRUCTIONS.md, docs/skills/masora/SKILL.md,
  tests/test_docs.py.
- [x] Standing orders + search before memory (rollout evidence: an agent
  described itself as "I only write when told; I don't consult actively; the
  facts come to me via the graph"): the "When to note" opening reframed as
  STANDING ORDERS — note when a trigger fires, without being asked, without
  asking permission; proactive capture is safe because everything is born
  `source: llm`, `unverified` (review is the trust path); waiting loses the
  moment and the knowledge. "Search before investigating" gains the
  before-memory rule: product-semantics/architecture/decision questions
  `search` the base BEFORE answering from memory or external docs — web/doc
  confirmation is the fallback, not the default. → docs/AGENT_INSTRUCTIONS.md,
  docs/skills/masora/SKILL.md, tests/test_docs.py.
- [x] The CHANGELOG-invariant guard (the miss: two stacked `## [Unreleased]`
  headers survived several doc passes and a release sed converted BOTH into
  duplicated `## 0.3.2` sections — every pass diff looked fine in
  isolation). tests/test_docs.py gains three guards over the GLOBAL
  structure: no duplicated `## <version>` header; at most one
  `## [Unreleased]`; version sections sort newest-first (monotonic
  non-increasing semver) — failures name the offending header(s) and their
  line numbers; HTML comments are stripped first so the entry template's
  `## [X.Y.Z]` line cannot trip them. → tests/test_docs.py.
- [x] User-friendly skill installation (the curl runbook dies): the skill
  MOVES into the package (`masora/skills/masora/SKILL.md` — hatchling ships
  the package tree; one canonical copy, the docs/skills copy deleted; the
  test_docs sync guards read it via importlib.resources — the source of
  truth stays docs/AGENT_INSTRUCTIONS.md). NEW `masora skill install`
  (writes the packaged SKILL.md into every DETECTED agent-framework skills
  dir — ~/.claude, ~/.config/opencode, others skipped silently; creates the
  target dirs; overwrites on re-run = the update path;
  `installed:`/`updated:` per target; nothing found → the message points at
  `masora skill print`; exit 0) + `masora skill print` (the content to
  stdout for any other mechanism); the framework roots derive from
  Path.home() (tests inject the home). setup/init print `masora skill
  install`. README's story: uv tool install → setup → skill install (no
  curl). → masora/skill.py, masora/cli.py, masora/setup.py, masora/init.py,
  pyproject (no change needed — the package tree carries it),
  tests/test_skill.py, tests/test_docs.py, README, docs/ARCHITECTURE.md.
- [x] `masora explain <base-dir> <lineage-id> [--repo]` + the `explain` MCP
  tool (PROMOTED out of out-of-scope — the rollout lesson: an agent wanting
  one lineage's full story improvised a massive rg over masora's directories
  and read RAW event files, which carry NO status, so a refuted/doubted
  claim looked valid): the fresh fold status (never the index), the
  effective version's summary/statement/questions, the anchors with their
  current match state (matched/changed/not_found via the providers with a
  repo; unknown otherwise), the full event chain in ULID order and the
  active verify's evidence in full; unknown id → `E-EXPLAIN-UNKNOWN`; the
  base gate applies; nothing written, ever. → `masora/explain.py`,
  `masora/mcp.py`, `masora/cli.py` (BASE_COMMANDS gains explain),
  `masora/diagnostics.py` + docs/TROUBLESHOOTING.md, README,
  docs/ARCHITECTURE.md, tests/test_explain.py + tests/test_mcp.py,
  docs/AGENT_INSTRUCTIONS.md + the skill (the tools list now eight).
- [x] The `keywords` field (the questions' sibling): claim-only, optional,
  1–10 non-empty single-line alternate-vocabulary strings (synonyms, domain
  terms, event/test/component names), exact duplicates rejected, no
  fold/anchor/lineage semantics, format_version stays 1; `E-KEYWORDS` (the
  diagnostics two-way row); the secret scan covers the items; `note` accepts
  + persists (minItems 1, maxItems 10; the four-part description); the
  `keywords` FTS table — SCHEMA_VERSION "4" (disposable rebuild,
  E-IDX-CORRUPT for foreign versions) — and the THREE-source search union
  (content + questions + keywords) with matched keywords rendered; the
  facts contract untouched (asserted). → masora/schema.py, masora/write.py,
  masora/mcp.py, masora/index.py, FORMAT.md §4,
  docs/TROUBLESHOOTING.md, tests.
- [x] Search discoverability: every hit group (CLI + MCP) ends with
  `details: masora explain <lineage>` — the door to the full story. →
  masora/cli.py, masora/mcp.py, tests.
- [x] The retrieval-budget skill pass (rollout lesson: rg-as-entry-point
  sub-agent briefs bypassed the graph): a `## Retrieval budget` section —
  the ORDER (masora search, retry ONCE with alternate words → `explain`
  before relying → cppgraph for C++ structure → ONE narrow text search ONLY
  outside the graph's index (comments, doc-comments, non-C++ tests,
  configs, prose), never repo-wide, never silently broadened); the
  anti-grep rule in "How to note well" is now two-sided (graph for symbols/
  structure; targeted text search legitimate for what the graph does not
  index); the tests-as-evidence rule in "Verify discipline". →
  docs/AGENT_INSTRUCTIONS.md, docs/skills/masora/SKILL.md,
  tests/test_docs.py.
- [x] The cppgraph-side input hygiene + the configurable fact budget:
  docs/CPPGRAPH_INTEGRATION.md gains `## Input hygiene (cppgraph side)`
  (unknown parameters REJECTED — a typo'd param silently returns unfiltered
  results; an absent path/filter target = an explicit error, never a silent
  whole-repo broadening; strict-argument tests required) and §6's fact
  count is configurable (default 2 — e.g. CPPGRAPH_MASORA_MAX_FACTS; the
  ≤ 60-token guidance stands). MASORA_DESIGN §12 gains the OPEN
  cross-analysis tests×code idea (item 11). →
  docs/CPPGRAPH_INTEGRATION.md, MASORA_DESIGN.md §12.
- [x] The skill trigger fixed (live-rollout diagnosis: a "what happens when
  one updates the shard key" question was triaged as code-navigation and
  answered WITHOUT masora — the description's categorical list + the "not
  for general programming tasks" exclusion pushed behavior questions out,
  and nothing named "what happens when X" — the base's core content; two
  verified claims it missed: delete/insert ordering not guaranteed,
  updateLookup inapplicable). The frontmatter description now names the
  question type: "repository-specific behavior — including 'what happens
  when X' questions — architecture, product semantics, past decisions,
  trade-offs, or non-obvious conventions" (the exclusion stays). The
  "Search before investigating" section gains the TRIAGE rule (a "what
  happens when X" question is a knowledge question, not code navigation —
  search the base even when code pointers are requested; the recorded
  claims carry verified consequences a fresh code read under-weights).
  → masora/skills/masora/SKILL.md, docs/AGENT_INSTRUCTIONS.md,
  tests/test_docs.py.
- [x] The cppgraph-side self-check inventory (docs/CPPGRAPH_INTEGRATION.md
  `## 9`): the DIFF-able checklist of everything the cppgraph side must have
  implemented — injection scope, binary detection, the flag, the spawn
  (timeout/detached stdin/tree-kill/stdout cap), the fail-closed parser, the
  rendering rules (budget, trust matrix, NOT envelope, no caching),
  repo_root semantics, the PENDING items (input hygiene + the configurable
  fact count), the read-only invariants — each with its verification shape
  (a behavior or a test); the cppgraph agent diffs it against its own code
  and implements the missing items. → docs/CPPGRAPH_INTEGRATION.md §9.
- [x] `masora search <query>` — the base-dir positional is optional: omitted,
  the base resolves like `masora facts` and the MCP tools (mappings on the
  normalized `origin` remote, then `default_base`, MASORA_DESIGN.md §9) and
  the header prints the resolved base; an explicit base_dir still wins and
  the base gate is unchanged (skipped when None — resolution produces its own
  refusal). New `E-SEARCH-NO-BASE` refuses exit 1 on stderr with the
  cause-specific remedy (not a Git checkout / no readable origin / unmapped
  repo with no default_base / broken mapping or config — "run masora setup
  --base <url> in this checkout, or pass the base directory explicitly").
  → `masora/cli.py` (`_run_search`, `_no_base_message`),
  `masora/diagnostics.py` + docs/TROUBLESHOOTING.md, docs/ARCHITECTURE.md,
  MASORA_DESIGN.md §12 (single-base-per-project decision), tests/test_index.py
  (3 tests).
- [x] Match-all search (rollout lesson: the atomicity audit wanted "all
  LLM-authored claims" and `masora search '*'` died with E-IDX-QUERY — FTS
  MATCH has no match-all — so the agent fell back to grepping the base's RAW
  event files, bypassing fold/statuses/refutations): the `*` query is the
  enumeration sentinel — CLI + MCP `search` return EVERY indexed lineage (its
  displayed version) with the full status tuple, tombstoned lineages stay
  excluded, W-IDX-STALE unchanged; the help text + docs name it. →
  masora/index.py, masora/cli.py, masora/mcp.py, README,
  docs/ARCHITECTURE.md, tests/test_index.py
  (`test_search_star_enumerates_every_lineage`,
  `test_search_star_renders_details_line_and_statuses`,
  `test_search_star_on_empty_base_prints_no_results`),
  tests/test_mcp.py (`test_mcp_search_star_enumerates`).
- [x] Anti-grep-the-base rule (same rollout lesson: the grep fallback is the
  exact anti-pattern — raw event files carry NO status): the `## Retrieval
  budget` section names the base itself as off-limits to text search —
  enumerate through `search '*'`, detail through `explain`, staleness through
  `list_stale`, NEVER grep the base's `*.md` event files; mirrored
  byte-identical into the skill. → docs/AGENT_INSTRUCTIONS.md,
  masora/skills/masora/SKILL.md, tests/test_docs.py.
- [x] Sync-time stacked-note audit (owner's ruling: a multi-fact note is
  tolerated locally but must not reach the shared base — the publication gate
  is where containment matters): `sync` audits the pending set with stacking
  heuristics (statement length, anchor count, anchors spanning several files,
  question count — thresholds calibrated against the real base: the 7 known
  block claims fire, the 125 clean ones pass); flagged lineages are named one
  per line with their signals and the split remedy (atomic `note`s —
  corrections are new events, never edits); sync refuses (E-SYNC-STACKED)
  unless `--allow-stacked` (then a per-lineage W-SYNC-STACKED warning rides
  the plan). → masora/audit.py, masora/sync.py, masora/cli.py,
  masora/diagnostics.py + docs/TROUBLESHOOTING.md, MASORA_DESIGN.md §12,
  docs/ARCHITECTURE.md, tests/test_audit.py
   (`test_audit_pending_merges_signals_across_claims_of_a_lineage`),
   tests/test_sync.py.
- [x] The gc unpublished-lineage exception + the stacked reflex (owner's
  ruling: the split of a refused block claim leaves the ORIGINAL block claim
  in the pending set — it must be deleted locally, and since origin/main never
  saw it, its deletion must NOT append tombstone rows: dead-born ULIDs never
  reach the shared ledger). gc checks published-ness per requested lineage
  against origin/main's tree (one read-only `ls-tree` through
  `sync.git_env()`; missing origin/main ref or no origin ⇒ unpublished; git
  failure ⇒ `E-GIT`, never silent): published lineages keep today's
  `[[deleted]]` append (FORMAT.md rule 10, amended in the rule's voice),
  unpublished ones are removed locally with the plan label "unpublished —
  removed locally, no tombstone (origin/main never saw it)" and the summary
  split; the E-SYNC-STACKED remedy names the exact loop (split into one
  atomic note per fact, `masora gc --lineage <id>` the unpublished block
  claim, re-run sync); the agent instructions + skill gain the standing-order
  reflex (byte-identical sections). → masora/gc.py, masora/audit.py,
  masora/cli.py, masora/skills/masora/SKILL.md, docs/AGENT_INSTRUCTIONS.md,
  FORMAT.md, MASORA_DESIGN.md §12, docs/ARCHITECTURE.md, tests/test_gc.py,
  tests/test_sync.py, tests/test_docs.py.
- [x] The opencode slash command shipped with the skill (rollout friction, second machine: opencode never surfaces an installed skill as a typed /command — only Claude Code does, so nothing masora shipped gave an opencode user a real /masora). → new packaged template `masora/skills/masora/COMMAND.md` (frontmatter + `!`-injected `masora $ARGUMENTS` + an interpret-the-output body that applies the masora skill's rules), `masora skill install` writes it to `~/.config/opencode/commands/masora.md` when the opencode home is detected (same overwrite-as-update policy; Claude Code homes get NO command file — the skill already surfaces as a slash command there and a same-named command would shadow it), `masora skill print` stays skill-only, CLI help + README install story carry one clause each. Tests: `test_skill.py` (command file installed == packaged, absent without the marker home, absent with no homes).
- [x] First rollout: create the base on the author's `employees/` dir + Confluence install page (install, `masora setup --base <url>`, usage); migration to a dedicated repo if adopted. → DONE 2026-10-05: the base lives at 10gen/masora-mdb (the dedicated repo), the refoundation shipped it; the colleague sharing is the owner's move (onboarding = README + skill + hook install).
- [x] Agent-graded evaluation of the phase objective — the protocol is
  WRITTEN (docs/EVALUATION.md, pre-registered: paired A/B over ~20 tasks —
  8 templates grounded in the rollout base's recorded summaries + ≥ 4
  control tasks to detect false help; the repeated-wrong-deduction rubric
  with the claim list as the grader's reference; tool-call, total-token and
  injected-token accounting; seed-check, randomized task × condition order,
  the recording sheet; the verdict rule: strictly fewer repeated wrong
  deductions AND no token-cost regression beyond the injected tokens — the
  numbers decide adoption). → THE RUN happened 2026-10-03/04: FIVE scored
  batches (one voided, the dead cppgraph channel; the Mac's stale June
  checkout discovered; the final batch on the workstation against master:
  0 wrong deductions on BOTH sides — saturation —, WITH making 9.5% fewer
  tool calls, tokens +0.84% — the per-turn hint repetition). Verdict FAIL
  per the letter; the delivery PROVEN end to end; the record in the local
  sheet (off-repo).

Clarifications to settle as each task starts (final audit 2026-09-25):

- `check` append-only baseline: diff against `origin/main` by file content; distinguish a `gc` whole-lineage deletion from tampering; tolerate dangling events across PRs (index warns and ignores).
- Index location and scope: one index per base × code repo; rebuild triggers (write, pull, HEAD change, cppgraph reindex); full rebuild (disposable).
- Contract for cppgraph reading the index: path discovery, schema version, concurrent readers, which checkout the statuses were computed for.
- Neighbour-snapshot cap for hub symbols (deterministic truncation + `truncated` flag).
- Credential-shaped content: detector (gitleaks-style patterns + entropy), scanned fields, reject-with-error at `note`.
- YAML details: monotonic ULID generation; `unanchored` reason field name (distinct from `reason`); `ambiguous` outcome at `note` returns candidates and writes nothing.
- MCP transport (stdio) and the envelope JSON shape (cap + omitted-count fields).
- Envelopes always show `source` (+ `name`/`effort` when present — FORMAT.md unified provenance; solo-base loophole: nothing prevents self-verifying Stop-hook extractions; review is the trust path).
- `cost_tokens` is passed by the agent when it knows it (skill guidance); the tool never invents it.

Out of scope:

- Non-code anchor providers (`file`, `url`).
- CI pipeline wiring (publication is PR-based; `masora check` runs locally in `sync`).

(Formerly out of scope, since SHIPPED: `unrefute` and `recheck`/`history`
— Phase 6/8; `explain` — the checklist; `same-as` — Phase 8 wave 5.)

### Phase 2 — beyond cppgraph

Deferred — a spec seed recorded on 2026-09-29; reopen when non-code knowledge
is wanted, without cppgraph.

- [x] Agent hooks (an injection channel without cppgraph):
  - `SessionStart`: background pull of the base with silent failure, plus a summary of stale lineages;
  - `UserPromptSubmit`: FTS over the prompt, injection of 2-3 claims;
  - strict caps (summary ≈ 100 tokens, 2-3 claims per prompt);
  - FTS thresholds (minimum prompt length, minimum score — search is lexical, false positives are a risk);
  - injected-token accounting in the evaluation protocol;
  - purpose = non-code knowledge, without cppgraph.
  → DONE 2026-10-04/05: the SessionStart hook shipped in Phase 6's wave 6b,
  the UserPromptSubmit hook in the eval's fix-recall round (both claude-native,
  opencode = the snippet degradation; thresholds/caps/budgets as §10.1
  constants; verified end to end in real sessions).

- [x] Code branches and source versions: qualify statuses by the code state
  they were established against — ONE shared base, usable across versions
  and branches (owner seed 2026-10-02, ruled IMPORTANT: "what happens when I
  travel back in time in my codebase? … one knowledge base served over
  different versions, different branches"). The real-world scale makes this
  a core use case, not a refinement: release-train branches of a large
  codebase, worked on by a large distributed team at various points of each —
  most recall will happen OFF the branch a claim was established on.
  Owner-endorsed shape: automatic
  CONTEXT STAMPING at write/verify time — every claim and verify records
  `context: {repo, branch, commit}`, captured by the write path exactly like
  fingerprints and snapshots (the agent cannot forget it); provenance, NOT
  truth — the fold never depends on it, the shared append-only ledger is
  unchanged. The mental model: the fingerprint answers "does it apply
  HERE" (content-based matching already does per-version applicability —
  identical content on another branch or an older commit stays `current`),
  the stamp answers "where does it come from and where has it applied".
  Verification accumulates per version: one lineage carries several verify
  events, each stamped with its own context — verified on `main@a1b2` AND
  on `feature/x@cd3` live in the same lineage; the existing lazy re-verify
  rule is the engine (a claim stale here with evidence anchored on
  `main@abc` is re-verified HERE, the new verify stamps THIS context — the
  base enriches at every version traversed instead of diverging). Recall
  must stop lying when the anchored symbol does not exist in the asking
  checkout (an old commit): today it reports `unknown` — indistinguishable
  from a provider outage — the stamped knowledge becomes `off-version`
  ("established on main; that symbol does not exist in your version").
  Forbidden by the ruling: forking the base per branch (kills the one-base
  property), putting the branch inside the fold (truth becomes reader-
  dependent, incompatible with the shared ledger), duplicating claims per
  version (one lineage, multiple verifications). Concrete surfaces: FORMAT.md
  optional `context` field (compatible addition — bump format_version or
  not: settle at design); the index indexes the stamps (filters: established
  on this branch / verified on main but stale here); the status tuple gains
  the qualification (`verified(<branch@sha>)` and an `off-version` flag or
  equivalent); recall/search/facts/MCP report the qualification. Open
  questions to settle at design time: exact stamp shape (does branch belong
  in it, or is commit enough — branches are movable pointers);
  `off-version` as a new flag vs a qualification of the existing tuple; how
  `restored` interacts with branch switches (main → feature → main);
  whether un-stamped legacy events default to a stamp or stay unqualified;
  whether the index stays one-per-checkout or gains a per-branch key.

<!-- Block template to duplicate per phase:

### Phase N: <name>

Objective:

Tasks:
- [ ] ...

Out of scope:

-->
