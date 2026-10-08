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

Previous wave: Phase 7 (recall hygiene) — COMMITTED as 77e3df5 and
released in 0.8.1 (verified against `git log` 2026-10-08; the earlier
"uncommitted" note here was stale and wrong).

Next candidates (TODO.md): the real-usage feedback from the colleagues'
test phase, the check-level keywords warning (deferred until the nudge
proves insufficient), the inline `sym:` search form (deferred), the
per-branch context stamping seed (Phase 2).
