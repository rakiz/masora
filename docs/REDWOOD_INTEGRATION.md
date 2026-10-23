# redwood → Masora write/read contract

What **redwood** must provide so Masora can accept its diagnostics as
knowledge and serve them back — the obligations on the redwood side,
stated from the Masora side. Status: **contract draft** — redwood's own
`docs/masora_integration.md` sketches the gate; this document is the
binding requirements list Masora will hold the implementation against.
Nothing in the integration exists in code yet on either side; when it
does, each item below must be verifiable against it.

The frame (redwood's own doc, quoted): *"everything masora-side belong[s]
to masora. Redwood adapts to masora's write [path]"* — and redwood never
writes automatically.

## 1. What redwood must provide to WRITE into a base

1. **Append-only discipline (FORMAT.md §1, non-negotiable).** Redwood
   creates new event files and never modifies, rewrites or deletes an
   existing event — corrections are new claim versions, refutes, or
   unrefutes. A re-run of the same investigation must produce a no-op
   (redwood's content-hash ledger is the natural carrier of this; Masora
   relies on it).
2. **Human-gated, selective writes only.** The write happens at
   investigation end, listing exactly what would be written; the human
   pick (none / all / a subset) authorizes exactly those events. No
   background, automatic or per-diagnostic write ever touches a base.
3. **Full provenance on every event.** Each claim version carries
   `source: llm`, the writer's self-signed `name` (model identity) and
   `effort`. Redwood MUST NOT forge `source: human` — the MCP write
   surface refuses it and the integration will refuse it harder.
4. **No invented anchors.** v1 anchors are `code` only (SCIP strings,
   verbatim-matched). Redwood has no symbol resolver; it MUST NOT guess
   or synthesize symbol identities. Until a SCIP string is supplied
   (via cppgraph), redwood writes **unanchored** claims — the
   `unanchored` flag is their validity signal — or defers the claim.
5. **FORMAT-vocabulary only.** Event kinds, flags, statuses and field
   enums come from FORMAT.md as-is. A new kind or field (e.g. redwood's
   `mechanism`/`known_issue` partition) is negotiated as a FORMAT.md
   amendment in THIS repo first, then adopted redwood-side — never
   invented in the writer.
6. **No self-managed lifecycle of Masora data.** No cross-lineage
   deletion, no gc, no tombstone surgery: whole-lineage deletion belongs
   to `masora gc`. Redwood's own `delete` command must not have a Masora
   side effect until this contract defines one.
7. **Read-back symmetry.** After a gated write, redwood verifies the
   events landed by reading them back through Masora's read surface —
   the gate writes what the lookup then sees. Write and read go through
   the same contract, so nothing is visible to one and invisible to the
   other.

## 2. What redwood must provide to READ from a base

8. **Reads only through Masora's surfaces** (MCP tools / `masora facts`
   / `masora search`), never by parsing Masora's SQLite index — the
   index schema is internal and version-gated (mirror of the cppgraph
   side's §7 invariant).
9. **Statuses are evidence labels, consumed as such.** `unverified` is a
   hypothesis, `stale`/`suspect`/`doubted` demand re-verification before
   reliance, `verified(human)` is trusted, `verified(llm)` is re-verified
   in code when a task depends on it (docs/AGENT_INSTRUCTIONS.md rules,
   applied to redwood's agent).
10. **Fail-closed reads.** Unknown contract version, unavailable index,
    unreadable base: redwood skips the lookup and says so in its triage
    record (its own skill already commits to "if unavailable, say so and
    move on") — never errors into the triage loop, never guesses.

## 3. Governance

11. **This document is the contract of record.** Shape or semantic
    changes are amendments here (Masora repo) first; redwood adapts.
    The reverse path (friction found redwood-side) is reported back here
    as a proposed amendment, never patched around locally.
12. **`logv2` ids are redwood-native.** Masora records them as ordinary
    claim content (notes, evidence pointers); it does not resolve them.
    Resolution log→symbol stays redwood↔cppgraph; Masora holds the
    resulting knowledge, not the log linkage. Redwood must not ask the
    write path to carry executable references.

## 4. Non-goals (Masora will not provide, redwood must not expect)

- **No automatic ingestion** of redwood reports into a base: the human
  gate is the integration's trust root.
- **No symbol resolution from Masora**: anchors enter as final SCIP
  strings or stay unanchored; the logv2-id → symbol hop is cppgraph's.
- **No redwood-owned schema**: no custom event files, no parallel
  storage format inside a base directory.
