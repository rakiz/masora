# INPROGRESS

## Current phase

Release candidate 0.10.0rc1 + the Phase 5 evaluation re-run (TODO.md
Phase 5). The rc is tagged, the eval exercises it; corrections land as
ordinary commits (no release); when everything is corrected and green the
official 0.10.0 is tagged on the final state.

### 0.10.0rc1 + the evaluation re-run

Objective: the go/no-go verdict — the Phase 5 run of 2026-10-03 was VOID
(0 injections in 80 runs, the dead cppgraph channel), the amended protocol
(docs/EVALUATION.md, 2026-10-04) is the rule, the re-run computes THE
verdict. Reference: TODO.md Phase 5.

- [x] Housekeeping — INPROGRESS's stale next-candidates corrected (the
  per-branch context stamping SHIPPED in 0.8.0, commit d07e913 — the stale
  note misdirected a session 2026-11-21); TODO's Phase 1 out-of-scope list
  purged of shipped items (unrefute/recheck/history/same-as).
- [x] Version bump 0.9.0 → 0.10.0rc1 (pyproject, CHANGELOG section, local
  tag v0.10.0rc1 — NOTHING pushed).
- [ ] Preflight — the cppgraph injection channel verified actually FIRING
  (≥ 0.4.8, facts contract v2/v4 accepted); the eval machine, task
  templates and the local sheet ready; seed checks.
- [ ] The batch — ~20 tasks × 2 conditions per docs/EVALUATION.md; artifacts
  off-repo (the private sheet).
- [ ] Grading + the verdict recorded; fixes (if any) as ordinary commits;
  re-runs per the protocol's amendment rule.
- [ ] All green → the official 0.10.0 (CHANGELOG section renamed/dated,
  pyproject 0.10.0, tag v0.10.0 — push on the owner's word).

## Ledger

(new entries per delegation)

## Ledger

W4 record: design ses_e02404fb5ffe3lGMZYBV7JvDyy (2 rounds; owner ruling —
FORMAT §5.1 amendment), design review ses_e023f54a2ffe9xJt86MVFthy9M
(NEEDS-REDESIGN scoped, M1–M5), impl ses_e023aa0aeffem7kJfr0vypxkDm
(3 rounds), code reviews ses_e02189344ffesd2cwctnE4H9op
(APPROVED-WITH-MINORS) + ses_e020e9475ffex03JMPA6bH3TQV (closed).

Earlier waves:
W1: design ses_e0598ff18ffe61q0ABMrvU3uh4 (2 rounds), design reviews
ses_e0597b1abffeDfkPKYLwVu43UT + ses_e05927856ffepFIU2eG25REhwe, impl
ses_e0572b492ffe7XFkyZ7YzSoCpJ (2 fix rounds), code reviews
ses_e055abe68ffetQ1CkW8diacmEc + ses_e054f1dc7ffePudKOHzGLtdGwS.
W2 design: ses_e05333c87ffe8nIK4fdrg874s7 (3 rounds), design reviews
ses_e04f95c6cffedpn5h7wqwhNJg3 + ses_e04f1274dffeTCzdCztHiJd61I; impl
ses_e04d29640ffe1z0oCe96GpPFNG (3 rounds), code reviews
ses_e04aa6ab2ffe2TiDgZKGDJ2j0s + ses_e047e3b99ffeDVDmGo5BCU806Z.
W3 design: ses_e046b89e6ffedVFKQ5QECXYPMh (2 rounds), design review
ses_e0465a5d1ffeh7biss3laxDzg0; impl ses_e046069ffffeam0Oj6HP8dN1oG
(4 rounds), code reviews ses_e0449e28fffe9fSD8MirI1L0zx +
ses_e043f0ad1ffelquAI2jOzprk7V + ses_e02507bd8ffeCVmbiLMyVcnlzR.
