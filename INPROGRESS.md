# INPROGRESS

## Current phase

**Working now:** product-wide coherence & cleanup review (owner-requested
2026-10-09, after Phase 8 closed — dev-workflow §9 extended to the whole
product): docs vs actual behavior, stale planning content, duplicates
across docs/files, orphan files.

- [x] Design/planning: scope the review — read-only pass over every pushed
  doc (README, SPEC, FORMAT, MASORA_DESIGN, CONVENTIONS, AGENT_INSTRUCTIONS,
  docs/*), the workflow state files (TODO/INPROGRESS/CHANGELOG), the packaged
  skill, and the repo tree (orphans, stale companions); report findings
  ranked MAJOR/MINOR/IGNORABLE; the owner decides what gets applied, then
  the cleanup ships as its own commit (suite must stay green;
  `tests/test_docs.py` two-way sync is the mechanical backstop).
  KNOWN ALREADY (to verify + fold into the report): TODO.md:560
  "Symbol-addressed search fallback" is a stale duplicate — shipped in
  Phase 7 (TODO.md:162-168, `[x]`).
  → Applied (owner-approved fixes, 2026-10-09): SPEC console-script + `same-as`
  kind; missing `unrefute` bullet in both tool lists; CHANGELOG Wave 1-3
  entries; 3 orphan artifacts untracked (+2 gitignore patterns); new
  test_docs guards (MCP tool list vs registry, pinned version numbers,
  console scripts vs pyproject); CPPGRAPH_INTEGRATION status/anchor/row 5 +
  stale beta note removed; ARCHITECTURE facts version, index-location
  state-form, TODO dropped, empty "Not built yet" section removed; DESIGN
  doc Status → IMPLEMENTED; MASORA_DESIGN status line refreshed; TODO line 9
  + stale duplicate removed; FORMAT.md stamp line → §12.16(q); cli root help;
  TROUBLESHOOTING E-MCP-HUMAN remedy.

Out of scope: any behavior/code change beyond doc/file cleanup; edits to
repos other than Masora; releasing (owner decides timing separately).
