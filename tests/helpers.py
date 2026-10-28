"""Test helpers: canonical block-style YAML emitter, event builders, stub cppgraph."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path

from masora.index import normalize_source

OMIT = object()

SHA = "0123456789abcdef0123456789abcdef01234567"
FP = "ab" * 8
FP2 = "cd" * 8
IDENT_MAIN = "scip-clang cxx . . example#foo()."
IDENT_OTHER = "scip-clang cxx . . example#bar()."

ULID_L1 = "01J8Z3K0000000000000000000"
ULID_V1A = "01J8Z3K0000000000000000001"
ULID_D1A = "01J8Z3K0000000000000000002"
ULID_U1A = "01J8Z3K0000000000000000003"
ULID_R1A = "01J8Z3K0000000000000000004"
ULID_V2A = "01J8Z3K0000000000000000005"
ULID_L2 = "01J8Z3K0000000000000000006"
ULID_L3 = "01J8Z3K0000000000000000007"
ULID_V3A = "01J8Z3K0000000000000000008"


def scalar(value: object) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def emit(value: object, indent: int = 0, parent_key: str | None = None) -> str:
    pad = "  " * indent
    if isinstance(value, dict):
        identity_keys = parent_key in ("neighbours", "snapshots", "lines")
        lines = []
        for key, item in value.items():
            key_text = scalar(key) if identity_keys else str(key)
            if isinstance(item, dict):
                if item:
                    lines.append(f"{pad}{key_text}:")
                    lines.append(emit(item, indent + 1, key))
                else:
                    lines.append(f"{pad}{key_text}: {{}}")
            elif isinstance(item, list):
                if item:
                    lines.append(f"{pad}{key_text}:")
                    lines.append(emit_list(item, indent + 1, key))
                else:
                    lines.append(f"{pad}{key_text}: []")
            else:
                lines.append(f"{pad}{key_text}: {scalar(item)}")
        return "\n".join(lines)
    if isinstance(value, list):
        return emit_list(value, indent, parent_key)
    return scalar(value)


def emit_list(items: list, indent: int, parent_key: str | None = None) -> str:
    pad = "  " * indent
    lines = []
    for item in items:
        if isinstance(item, dict):
            text = emit(item, indent + 1, parent_key)
            child_pad = "  " * (indent + 1)
            first, _sep, rest = text.partition("\n")
            lines.append(f"{pad}- {first[len(child_pad) :]}" + (f"\n{rest}" if rest else ""))
        else:
            lines.append(f"{pad}- {scalar(item)}")
    return "\n".join(lines)


def anchor(
    identity: str = IDENT_MAIN,
    fingerprint: str = FP,
    snapshot: dict | None | object = None,
    **extra,
) -> dict:
    if snapshot is None:
        snapshot = {"edges": FP, "neighbours": {IDENT_OTHER: FP}}
    result = {
        "provider": "code",
        "identity": identity,
        "fingerprint": fingerprint,
        "snapshot": snapshot,
    }
    result.update(extra)
    return result


def make_claim(uid: str, lineage: str | None = None, **overrides) -> dict:
    data = {
        "format_version": 1,
        "id": uid,
        "lineage": lineage or uid,
        "kind": "claim",
        "class": "semantic",
        "source": "llm",
        "summary": "One line summary",
        "statement": "Full statement.",
        "anchors": [anchor()],
        "recorded_at": {"commit": SHA, "graph_commit": SHA},
        "unanchored": False,
    }
    return apply_overrides(data, overrides)


def make_verify(uid: str, lineage: str, targets: str, **overrides) -> dict:
    data = {
        "format_version": 1,
        "id": uid,
        "lineage": lineage,
        "kind": "verify",
        "targets": targets,
        "source": "llm",
        "verified_at": {"commit": SHA, "graph_commit": SHA},
        "evidence": ["replay: 3 edges, expected 3"],
        "snapshots": {IDENT_MAIN: {"edges": FP, "neighbours": {IDENT_OTHER: FP}}},
    }
    return apply_overrides(data, overrides)


def make_doubt(uid: str, lineage: str, targets: str, kind: str = "doubt", **overrides) -> dict:
    data = {
        "format_version": 1,
        "id": uid,
        "lineage": lineage,
        "kind": kind,
        "targets": targets,
        "source": "human",
        "recorded_at": {"commit": SHA, "graph_commit": None},
        "reason": "A reason.",
    }
    return apply_overrides(data, overrides)


def make_same_as(uid: str, lineage: str, targets: str, canonical: str, **overrides) -> dict:
    """A `.same-as` dedup event (DESIGN-replay-recheck-same-as.md §4): lives
    in the DUPLICATE lineage, targets its founder, points `canonical` at the
    canonical lineage's founder."""
    data = {
        "format_version": 1,
        "id": uid,
        "lineage": lineage,
        "kind": "same-as",
        "targets": targets,
        "canonical": canonical,
        "source": "human",
        "recorded_at": {"commit": SHA, "graph_commit": None},
        "reason": f"Duplicate of {canonical}: same anchors, same statement.",
    }
    return apply_overrides(data, overrides)


def apply_overrides(data: dict, overrides: dict) -> dict:
    for key, value in overrides.items():
        if value is OMIT:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def render_event(data: dict, body: str = "") -> str:
    return f"---\n{emit(data)}\n---\n{body}"


def write_event(base: Path, relpath: str, data: dict) -> Path:
    path = base / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_event(data), encoding="utf-8")
    return path


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint_doc(
    repo: Path,
    commit: str | None,
    symbols: dict[str, tuple[str, int, int | None]] | None = None,
    calls: list[tuple[str, str]] | None = None,
) -> dict:
    """The `cppgraph fingerprints` v1 document for a fixture repo — the
    test-side oracle for what the real command answers over this source.

    `symbols` maps symbol string -> (repo-relative path, 0-indexed definition
    line, 0-indexed body-extent end line or None); `calls` lists (caller,
    callee) pairs. The per-symbol math (definition-range normalization, the
    edge-set hash, the 1-hop caller \u222a callee neighbour map) mirrors the
    contract pinned in cppgraph's fingerprints module; a symbol whose file is
    missing, escaping or out of range is `found: false` — never a guess.
    """
    symbols = symbols or {}
    calls = calls or []
    callees = {s: sorted({c for a, c in calls if a == s}) for s in symbols}
    callers = {s: sorted({a for a, c in calls if c == s}) for s in symbols}
    resolved_root = repo.resolve()

    def definition_fingerprint(identity: str) -> str | None:
        spec = symbols.get(identity)
        if spec is None:
            return None
        rel, line, end = spec
        path = (resolved_root / rel).resolve()
        if not path.is_relative_to(resolved_root) or not path.is_file():
            return None
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return None
        end_line = end if end is not None else line
        if line < 0 or line >= len(lines) or end_line < line or end_line >= len(lines):
            return None
        return digest(normalize_source("\n".join(lines[line : end_line + 1])))

    def edge_set_hash(identity: str) -> str:
        return digest("\n".join(callees[identity]))

    entries = []
    for identity in symbols:
        fingerprint = definition_fingerprint(identity)
        if fingerprint is None:
            entries.append({"symbol": identity, "found": False})
            continue
        neighbours: dict[str, str] = {}
        for nid in callers[identity] + callees[identity]:
            if nid != identity:
                neighbours[nid] = edge_set_hash(nid)
        entries.append(
            {
                "symbol": identity,
                "found": True,
                "definition_fingerprint": fingerprint,
                "edge_snapshot": {
                    "edges": edge_set_hash(identity),
                    "neighbours": dict(sorted(neighbours.items())),
                },
            }
        )
    return {
        "contract_version": 1,
        "repo_root": str(resolved_root),
        "graph_source_commit": commit,
        # repo_head / graph_behind_head are computed LIVE by the stub binary
        # (git rev-parse / merge-base over --repo), like the real command.
        "repo_head": None,
        "graph_behind_head": False,
        "symbol_format": 1,
        "symbols": entries,
    }


_STUB_TEMPLATE = """#!/usr/bin/env python3
import json, subprocess, sys, time

spec = json.loads({spec!r})
mode = spec.get("mode", "ok")
if spec.get("log"):
    open(spec["log"], "a").write(" ".join(sys.argv[1:]) + chr(10))
if mode == "exit":
    sys.exit(1)
if mode == "hang":
    subprocess.Popen(["sleep", "12345"])
    time.sleep(300)
args = sys.argv[1:]
sub = args[0] if args else ""
symbols = spec.get("symbols", [])
calls = [tuple(pair) for pair in spec.get("calls", [])]

if sub in ("find", "callers", "callees"):
    # the query-command --json documents (schema:1): find resolves a
    # fragment by case-insensitive substring over the symbol identities;
    # callers/callees answer from the fixture calls pairs. A miss is a
    # schema:1 document with exit 1 (the query-miss discipline).
    if sub == "find":
        query = args[1]
        matches = [s for s in symbols if query.lower() in s.lower()]
        if not matches:
            print(json.dumps({{"schema": 1, "command": "find", "match_state": "none"}}))
            sys.exit(1)
        if len(matches) == 1:
            print(json.dumps({{"schema": 1, "command": "find", "match_state": "unique",
                               "unique_symbol": matches[0]}}))
            sys.exit(0)
        print(json.dumps({{"schema": 1, "command": "find", "match_state": "multiple",
                           "candidates": matches}}))
        sys.exit(0)
    symbol = args[1]
    if symbol not in symbols:
        print(json.dumps({{"schema": 1, "command": sub, "error": f"unknown symbol: {{symbol}}"}}))
        sys.exit(1)
    if sub == "callers":
        found = sorted({{a for a, c in calls if c == symbol}})
    else:
        found = sorted({{c for a, c in calls if a == symbol}})
    truncated = bool(spec.get("replay_truncated"))
    if truncated:
        found = found[:1]
    doc = {{"schema": 1, "command": sub, "symbol": symbol,
           "total": len(found), "truncated": truncated,
           sub: [{{"symbol": s}} for s in found]}}
    if truncated:
        doc["total"] = len(found) + 1
    print(json.dumps(doc))
    sys.exit(0)

repo = args[args.index("--repo") + 1]
head = subprocess.run(
    ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True
).stdout.strip()
commit = spec["doc"]["graph_source_commit"]
behind = False
if head and commit:
    probe = subprocess.run(
        ["git", "-C", repo, "merge-base", "--is-ancestor", commit, head],
        capture_output=True,
    )
    behind = probe.returncode == 0
doc = dict(spec["doc"])
doc["repo_head"] = head if head else None
doc["graph_behind_head"] = behind
requested = [
    args[i + 1] for i, a in enumerate(args) if a == "--symbol" and i + 1 < len(args)
]
# the real command emits entries ONLY for queried symbols (a no-symbol
# probe carries none)
doc["symbols"] = [e for e in doc["symbols"] if e.get("symbol") in requested]
if mode == "nocommit":
    doc["graph_source_commit"] = None
if mode == "version":
    doc["contract_version"] = 99
if mode == "garbage":
    print("<not json at all>")
    sys.exit(0)
print(json.dumps(doc))
"""


def install_stub_cppgraph(
    stub_bin: Path, doc: dict | None = None, mode: str = "ok", log: Path | None = None
) -> Path:
    """Write a stub `cppgraph` executable into `stub_bin` (already first on
    PATH via the `stub_bin` fixture): it emits the golden \u00a72 document
    (`doc`), computing repo_head/graph_behind_head live over `--repo` like
    the real command. `mode` overrides the happy path: `exit` (non-zero,
    silent stdout), `garbage` (unparsable stdout), `version` (unknown
    contract_version), `nocommit` (no graph_source_commit), `hang` (spawns a
    `sleep 12345` child then hangs — the timeout/tree-kill scenario)."""
    stub_bin.mkdir(parents=True, exist_ok=True)
    path = stub_bin / "cppgraph"
    spec = {"doc": doc or {}, "mode": mode}
    if log is not None:
        spec["log"] = str(log)
    path.write_text(_STUB_TEMPLATE.format(spec=json.dumps(spec)))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def install_stub_graph(
    stub_bin: Path,
    repo: Path,
    commit: str | None,
    symbols=None,
    calls=None,
    mode: str = "ok",
    log: bool = False,
    replay_truncated: bool = False,
) -> dict:
    """Full fixture: the dummy store marker under `<repo>/.cppgraph/` (masora
    locates the store by name only — it never opens it) plus the stub binary
    answering `fingerprint_doc(repo, commit, symbols, calls)`. The stub ALSO
    serves the query-command `--json` documents (`find` over the symbol
    identities, `callers`/`callees` over the fixture calls pairs), so
    replay and write-time fragment resolution run through the same stub.
    Returns the golden document so tests can pin expected fingerprints
    against it."""
    marker = repo / ".cppgraph" / f"{repo.name}.graph.db"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    doc = fingerprint_doc(repo, commit, symbols, calls)
    log_path = repo / ".cppgraph" / "spawn.log" if log else None
    stub_bin.mkdir(parents=True, exist_ok=True)
    path = stub_bin / "cppgraph"
    spec = {
        "doc": doc,
        "mode": mode,
        "symbols": list(symbols or {}),
        "calls": [list(pair) for pair in (calls or [])],
        "replay_truncated": replay_truncated,
    }
    if log_path is not None:
        spec["log"] = str(log_path)
    path.write_text(_STUB_TEMPLATE.format(spec=json.dumps(spec)))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return doc
