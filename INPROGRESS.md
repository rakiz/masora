# INPROGRESS

## Current phase

Phase 9 (TODO.md) — W2: environment sync (clone auto-alignment, E-MCP-GRAPH
split, index rebuild after sync).

### W2 — environment sync

Objective: kill the three environment-sync frictions from the rollout
reports. Reference: TODO.md Phase 9 W2.

- [ ] Design/planning — standard class: orchestrator designs, producer
  optional. Sub-items: (a) clone auto-alignment (fetch + ff-only before ANY
  gc/sync mutation; refuse with a diagnostic naming the remedy when ff is
  impossible); (b) E-MCP-GRAPH split (provider binary absent vs graph behind
  HEAD vs store absent); (c) index rebuild or explicit suggestion after
  sync.
- [ ] Implementation.
- [ ] Review (fresh instance).
- [ ] Pre-commit checks + commit (NO push).

## Ledger

(none yet for W2)

W1 record: design cheap-design ses_e0598ff18ffe61q0ABMrvU3uh4 (rev 1 + rev 2),
design reviews ses_e0597b1abffeDfkPKYLwVu43UT (NEEDS-REDESIGN) +
ses_e05927856ffepFIU2eG25REhwe (READY-AFTER-MINORS), impl cheap-code
ses_e0572b492ffe7XFkyZ7YzSoCpJ (2 fix rounds), code reviews
ses_e055abe68ffetQ1CkW8diacmEc (CHANGES-REQUIRED, minors) +
ses_e054f1dc7ffePudKOHzGLtdGwS (APPROVED-WITH-MINORS, one minor fixed).
