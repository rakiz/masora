# INPROGRESS

## Current phase

**Working now:** verification loop closure — replay, history/recheck,
same-as (TODO.md: deferred-until-×10 block + §12 item 6, owner un-deferred
2026-10-08).

- [x] Design: produce the design doc (structural-proof replay at verify + in
  check; `history` / `recheck` MCP tools; `same-as` duplicate-lineage
  handling), then an independent design review before any implementation.
  → DONE: docs/DESIGN-replay-recheck-same-as.md, 3 review rounds, owner
  decisions settled 2026-10-08 (doc §6). Next: Wave 1.
  NOTE: the design doc + the TODO/INPROGRESS Phase 8 edits are themselves
  UNCOMMITTED (git status 2026-10-08: `?? docs/DESIGN-…md`, `M TODO.md`,
  `M INPROGRESS.md`) — commit them with or before Wave 1.
- [x] Wave 1 — replay provider + MCP verify integration: DONE 2026-10-08.
  `ReplayResult` + `CppgraphRegistry.replay` (`masora/providers.py`: direct
  store reads, uncapped, test callers included; v1 whitelist `cppgraph.
  who_calls` / `cppgraph.what_it_calls`), `E-MCP-REPLAY` diagnostic +
  TROUBLESHOOTING row, `_tool_verify` replay-before-write (definitive
  mismatch/not_found → refusal, nothing written; unavailable/unsupported →
  honest two-step; match → replay evidence line), contract docs (SPEC.md,
  FORMAT.md §5.2 + examples, MASORA_DESIGN §12.16q superseded note), unit +
  MCP tests. Suite green (938 passed), ruff check + format green.
- [x] Wave 2 — check-side replay pass: DONE 2026-10-08. `masora check` gains
  `--repo` / `--replay` / `--no-replay` (replay defaults ON when a graph
  store is discovered, owner §6.7); the pass (`masora/replay.py`) runs as a
  SEPARATE pass after `check_base` with zero errors — `check_base` stays
  provider-free, sync never replays. Definitive mismatch/not_found →
  `W-REPLAY-MISMATCH` (WARNING ONLY, statuses as authored); unavailable/
  unsupported → re-scoped `W-REPLAY`; match → silent + `proof_replay:
  "match"`. New `E-REPLAY-NO-PROVIDER` (forced `--replay` with no store).
  TROUBLESHOOTING W-REPLAY re-scope + both new rows; ARCHITECTURE.md check
  description + README diagnostics list updated. CLI-level tests
  (tests/test_check_replay.py, 14) incl. check_base purity pin + the
  sync/gc/compact never-replay boundary test (design §2.3(c)). Review fixes
  applied 2026-10-08: one-proof-per-lineage + `proof_replay: "mismatch"`
  summary recorded in DESIGN §2.3/ARCHITECTURE; zero-structural-claims check
  with a discovered store prints the replay line, not the false standalone
  line. Suite green (952 passed), ruff check + format green.
- [x] Wave 3 — `history`: DONE 2026-10-08. New `masora/history.py`
  (`history_lineage`, exhaustive sibling of explain: every event of one
  lineage ULID-ordered, one block each with activity treatment active /
  refuted-by / inactive-with-why, per-verify doubted/refuted markers, folded
  status footer; provider-FREE — anchors render "not evaluated"; event-ULID
  and unique lineage-prefix resolution; ambiguous prefix refused with
  candidates; tombstoned lineage renders its tombstone). New
  `E-HISTORY-UNKNOWN` + TROUBLESHOOTING row. `history` MCP tool (TOOLS +
  dispatch; `repo_root` is base-resolution context only) and `masora
  history <base-dir> <id>` CLI wrapper. Docs: ARCHITECTURE.md (history
  section + tool-table row; tenth-tool note), README tool list + quick
  start, AGENT_INSTRUCTIONS + packaged skill history bullets, search
  descriptions now say "the history tool owns refuted archaeology" (no
  longer "a future history tool"). Tests: tests/test_history.py (11) +
  4 MCP tests incl. CLI/MCP parity and the handshake tool list. Review
  fixes applied 2026-10-08: footer never presents resolve_lineage's
  counterfactual resolution as fact — no provider renders `resolution:
  not evaluated (no provider; counterfactual fold resolution: …)`, the
  anchor-independent all-refuted case renders `none` (tool description +
  ARCHITECTURE updated; the old quirk-locking test replaced); private
  explain/checker helper imports kept with the deliberate-sharing comment
  (house idiom, cf. compact.py/gc.py); inline checker import hoisted to
  module top. Suite green (967 passed), ruff check + format green.
- [x] Wave 4 — `recheck`: DONE 2026-10-08. `recheck` MCP tool (TOOLS +
  dispatch, `_tool_recheck` in masora/mcp.py): guided re-verification of ONE
  claim version — mechanically collects fresh evidence (anchor fingerprints;
  drift → `E-MCP-DRIFT` refusing BOTH verdicts, owner decision §6.3 — fresh
  neighbour snapshots; structural claim → the recorded proof_query replayed
  via the Wave 1 adapter, evidence collection factored into
  `_fresh_anchor_evidence` shared with `_tool_verify`) then appends exactly
  ONE event via the existing write path (`write_and_check`, same atomicity):
  verdict verify → a fresh `.verify` (snapshots, verified_at, mechanical +
  agent evidence, reason as extra evidence context); verdict doubt → a fresh
  `.doubt` targeting the displayed version's newest active verify (reason
  mandatory). Refusal matrix per DESIGN §3.2/§6: definitive replay
  mismatch/not_found → verify refused `E-MCP-REPLAY` (nothing written), doubt
  still allowed; provider unavailable or tool unsupported → BOTH verdicts
  proceed via the honest "proof not replayed" two-step; semantic target → no
  replay. Id resolution per the history/explain precedent (claim version
  ULID / lineage / any event ULID / unique prefix; unknown or ambiguous →
  `E-HISTORY-UNKNOWN`); human source refused `E-MCP-HUMAN`. The agent decides
  the verdict — never an auto-verdict. CLI wrapper `masora recheck <base-dir>
  <id> --verdict …` mirroring the tool (CLI/MCP parity test); no new
  diagnostics (reuses E-MCP-DRIFT / E-MCP-REPLAY / E-HISTORY-UNKNOWN —
  TROUBLESHOOTING rows extended to name recheck). Docs: ARCHITECTURE.md
  (Recheck section + tool-table row; eleventh-tool note; stale "a future
  history tool" phrase fixed), README (tool list + quick-start line),
  AGENT_INSTRUCTIONS + packaged SKILL.md (eleven tools + recheck bullet).
  Tests: tests/test_mcp.py recheck block (13 after the review adds: structural match with replay
  evidence, mismatch refusal + doubt alternative, drift both-verdicts,
  unsupported two-step, semantic no-replay, unknown/ambiguous ids,
  doubt-without-reason, human refusal, CLI parity). One test fix: the
  unknown/ambiguous-id test's resolution sanity recheck used raw fixture
  claims whose anchors do not exist in the graph fixture — made them
  unanchored (the step exercises id resolution, not graph evidence).
  Review fixes applied 2026-10-08 (approve + 7 minors): DESIGN §3.2 CLI
  note (recheck ships the thin CLI wrapper, decision 2026-10-08 —
  history's precedent, no parallel writer) and the ReplayProvider code
  block's whitespace churn reverted (the block is deliberately left in its
  original layout — ruff format churns markdown code blocks, accepted
  exception); TROUBLESHOOTING `E-MCP-HUMAN` row names recheck;
  `_fresh_anchor_evidence` docstring states intent, not history;
  `parsed[claim_version]` in `_tool_recheck` documented as an invariant
  (displayed is `sel`-picked among the lineage's own parsed versions);
  two tests added — not_found refuses verify (proof symbol deleted from
  the store, anchors untouched → not drift) with doubt still targeting the
  pre-existing verify, and provider-unavailable end-to-end through
  `_tool_recheck` over a stub registry (server-level impossible by
  construction, like verify's). Suite green (979 passed), ruff check +
  format green (except the DESIGN doc block above).
- [x] Wave 5 — `same-as` dedup event: DONE 2026-10-09. Prerequisite LIFTED
  2026-10-09: the cppgraph facts-v4 reader is shipped (their 5f67c8e,
  verified against the contract: v4 pointer facts parse, v3+alias_of
  fail-closed rejection, resolution≠none / content-bearing pointers
  rejected). Implemented per DESIGN §4 + §6 (same-as event with `canonical`
  field; fold `alias_of` nullable ULID + oracle extension; index
  `lineages.alias_of` column + SCHEMA_VERSION bump; facts v4 emitted only
  when an active alias exists; gc refuses an actively-canonical lineage
  unless batched (E-GC-CANONICAL), dangling canonical = alias inactive +
  suspect, tombstoned = hard error on ACTIVE same-as only; compact skips
  aliased lineages at plan level + alias_of in observable_state; aliased
  lineages hidden from search with an omitted count, reachable on explicit
  demand — owner §6.5). New diagnostics E-SAME-AS / E-SAME-AS-CHAIN /
  E-GC-CANONICAL / W-SAME-AS-DUP + TROUBLESHOOTING rows; contract docs
  amended (FORMAT §1/§4/§5.5/§6/§7.10, SPEC out-of-scope removal,
  MASORA_DESIGN §12 item 6 + §6.2, CPPGRAPH_INTEGRATION v4,
  ARCHITECTURE, README). Tests: tests/test_same_as.py (23) + oracle
  extension + schema/facts/mcp/index additions. Review: 1 MAJOR
  (pointer-fact summary must use the CANONICAL founder — fixed) + 2 MINOR
  (pointer truncation preserves the suffix — fixed; wave label dropped
  from CPPGRAPH_INTEGRATION — fixed). Owner settled the one deviation
  2026-10-09: search hiding is mode-UNIFORM (any_version/`*` included),
  beyond the design's default-only wording. Suite green (1033 passed),
  ruff check + format green (except the DESIGN doc block).
  - [x] 5a — schema/parser/diagnostics: `same-as` in KINDS + FILENAME_RE +
    per-kind REQUIRED/OPTIONAL/FORBIDDEN (EventRecord.canonical);
    E-SAME-AS / E-SAME-AS-CHAIN / E-GC-CANONICAL / W-SAME-AS-DUP in
    diagnostics.py + TROUBLESHOOTING rows (same change); schema tests
    (round-trip, forbidden/required fields, canonical ULID).
  - [x] 5b — fold: `Event.canonical`, `LineageFold.alias_of` +
    `alias_dangling`, `fold_lineage(canonical_founders=…)` newest-active-
    wins alias step; `resolve_lineage` carries `alias_of` + dangling
    suspects the lineage; oracle extension in test_fold_bruteforce
    (same-as in the enumerated kinds + the two single-lineage properties
    exhaustive + refute-restores + newest-wins/dangling unit);
    cross-lineage fixture tests in tests/test_same_as.py (alias active /
    dangling / tombstoned-canonical / refute-restores / chains / mutual /
    founder-only target / dup warning).
  - [x] 5c — index: `lineages.alias_of` column + SCHEMA_VERSION "7";
    alias carried through `resolve_lineage` → `_write_db`.
  - [x] 5d — consumers: search hides aliased lineages in every mode with
    the `search_dedup_line` count (3-tuple capped searches; MCP + CLI
    render it; MCP/CLI descriptions updated); facts CONTRACT_VERSION v4
    emitted only when the index holds an active alias (per-fact nullable
    `alias_of`, pointer fact = `SAME-AS: <canonical founder summary> —
    duplicate of lineage <canonical>`, resolution none, no content
    payload; v3 byte-identical otherwise); explain/history render the
    SAME-AS pointer (dangling rendered honestly) and keep the full chain;
    gc `E-GC-CANONICAL` refusal with the same-invocation batch exception
    (aliased-lineage gc permitted); compact plan-level skip of aliased
    lineages (tombstone AND --rehome; skipped named in output) +
    `observable_state`/`_status_tuple` carry `alias_of` + `select_witness`
    must-keeps same-as and refutes-of-same-as + divergence test.
  - [x] 5e — contract docs: FORMAT.md (§1 kinds, §4 enum/canonical row/
    fields-per-kind/source/reason/evidence/timestamp sentences, §5.5
    template, §6 fold paragraph, §7.10 liveness + gc batch exception),
    SPEC.md (same-as removed from Out of scope), MASORA_DESIGN.md (§12
    item 6 un-postponed, §6.2 alias_of note, kinds lists, §7 note),
    docs/CPPGRAPH_INTEGRATION.md (producer-now-ships-v4 coupling note),
    docs/ARCHITECTURE.md (check pass 9, schema/search/facts/compact
    sections), README (kind list). Suite green (1031 passed), ruff check +
    format green (the DESIGN-doc markdown block stays the accepted
    exception).

Previous wave: Phase 7 (recall hygiene) — COMMITTED as 77e3df5 and
released in 0.8.1 (verified against `git log` 2026-10-08; the earlier
"uncommitted" note here was stale and wrong).

Next candidates (TODO.md): the real-usage feedback from the colleagues'
test phase, the check-level keywords warning (deferred until the nudge
proves insufficient), the inline `sym:` search form (deferred), the
per-branch context stamping seed (Phase 2).
