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
  Next: Wave 4 (`recheck`).

Previous wave: Phase 7 (recall hygiene) — COMMITTED as 77e3df5 and
released in 0.8.1 (verified against `git log` 2026-10-08; the earlier
"uncommitted" note here was stale and wrong).

Next candidates (TODO.md): the real-usage feedback from the colleagues'
test phase, the check-level keywords warning (deferred until the nudge
proves insufficient), the inline `sym:` search form (deferred), the
per-branch context stamping seed (Phase 2).
