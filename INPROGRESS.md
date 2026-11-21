# INPROGRESS

## Current phase

Phase 9 (TODO.md) — W3: duplicate candidates at write.

### W3 — duplicate candidates at write

Objective: before a note commits, surface near-matching lineages in the
did-you-mean style of resolve_anchors — the most costly mismatch reported
by the rollout sessions (search-before-write missed an existing claim
written in different vocabulary). Reference: TODO.md Phase 9 W3.

- [ ] Design/planning — delegated to a design producer + independent
  design review.
- [ ] Implementation.
- [ ] Review (fresh instance).
- [ ] Pre-commit checks + commit (NO push).

## Ledger

- 5 | W2 impl | cheap-code | masora/, docs/, tests/ (not the frozen four nor orchestrator files) | HEAD acaee04 | ses_e04d29640ffe1z0oCe96GpPFNG | done (3 rounds) | return in conversation
- 6 | W2 impl review | cheap-review | read-only | acaee04 + uncommitted W2 | ses_e04aa6ab2ffe2TiDgZKGDJ2j0s | done | CHANGES-REQUIRED (2 MAJOR + 5 MINOR)
- 6.1 | W2 re-review of fix delta | cheap-review (fresh) | read-only | same | ses_e047e3b99ffeDVDmGo5BCU806Z | done | APPROVED-WITH-MINORS (1 minor → fixed)

W1 record: design cheap-design ses_e0598ff18ffe61q0ABMrvU3uh4 (rev 1 + rev 2),
design reviews ses_e0597b1abffeDfkPKYLwVu43UT (NEEDS-REDESIGN) +
ses_e05927856ffepFIU2eG25REhwe (READY-AFTER-MINORS), impl cheap-code
ses_e0572b492ffe7XFkyZ7YzSoCpJ (2 fix rounds), code reviews
ses_e055abe68ffetQ1CkW8diacmEc (CHANGES-REQUIRED, minors) +
ses_e054f1dc7ffePudKOHzGLtdGwS (APPROVED-WITH-MINORS, one minor fixed).
W2 design record: cheap-design ses_e05333c87ffe8nIK4fdrg874s7 (3 rounds),
design reviews ses_e04f95c6cffedpn5h7wqwhNJg3 (NEEDS-REDESIGN on (a)) +
ses_e04f1274dffeTCzdCztHiJd61I (GO WITH RESERVATIONS → folded).
