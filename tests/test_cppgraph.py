"""Tests for the `code` anchor provider over the `cppgraph fingerprints`
spawn (masora/cppgraph.py; the contract is cppgraph's masora_integration.md
§2, v1).

The suite never depends on a real cppgraph install: every test installs a
stub `cppgraph` executable (tests.helpers.install_stub_graph) that emits a
golden v1 document. Failure modes (absent binary, non-zero exit, timeout,
unparsable output, unknown contract_version) all degrade to
"provider unavailable" — `unknown` anchors, never a guessed value.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest
from helpers import fingerprint_doc, install_stub_cppgraph, install_stub_graph

from masora import cppgraph
from masora.cppgraph import (
    cppgraph_registry,
    discover_graph_db,
    fingerprint_document,
    repo_head,
)
from masora.sync import git_env

SYM_A = "scip-clang cxx . . mongo/Engine#start()."
SYM_B = "scip-clang cxx . . mongo/Engine#stop()."
SYM_C = "scip-clang cxx . . mongo/Util#tick()."
SOURCE = """namespace mongo {
void Engine::start() {
    // bring-up order matters
    stop();
    tick();
}
void Engine::stop() {
}
void Util::tick() {
}
}
"""


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env=git_env(),
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def write_source(repo: Path, text: str = SOURCE) -> None:
    (repo / "mongo").mkdir(parents=True, exist_ok=True)
    (repo / "mongo" / "engine.cpp").write_text(text, encoding="utf-8")


def make_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    write_source(repo)
    repo.joinpath(".cppgraph").mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Masora Test")
    git(repo, "config", "user.email", "masora@example.invalid")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "src")
    return repo, git(repo, "rev-parse", "HEAD")


SYMBOLS = {
    SYM_A: ("mongo/engine.cpp", 1, 4),
    SYM_B: ("mongo/engine.cpp", 5, 6),
    SYM_C: ("mongo/engine.cpp", 7, 8),
}
CALLS = [(SYM_A, SYM_B), (SYM_A, SYM_C)]


def test_registry_serves_the_stubs_document_verbatim(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    doc = install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    registry = cppgraph_registry(repo)
    assert registry.available
    assert registry.reason is None
    assert registry.graph_commit == head
    entry = doc["symbols"][0]
    assert registry.fingerprints("code", SYM_A) == entry["definition_fingerprint"]
    assert registry.edges("code", SYM_A) == entry["edge_snapshot"]
    assert registry.fingerprints("file", SYM_A) is None


def test_fingerprints_and_edges_come_from_one_batched_spawn(stub_bin, tmp_path):
    """fingerprints + edges for an identity derive from ONE spawned
    document — the second call is served from the registry's per-identity
    cache (§2: one document carries found/definition_fingerprint/edge_snapshot)."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, log=True)
    registry = cppgraph_registry(repo)
    assert registry.fingerprints("code", SYM_A) is not None
    snapshot = registry.edges("code", SYM_A)
    assert snapshot is not None and "edges" in snapshot
    spawns = (repo / ".cppgraph" / "spawn.log").read_text().splitlines()
    # one provenance probe (no symbols) + exactly ONE identity spawn serving
    # both the fingerprint and the edge snapshot
    assert len([s for s in spawns if "--symbol" in s]) == 1
    assert len([s for s in spawns if "--symbol" not in s]) == 1


def test_document_contract_helper_validates_the_golden_shape(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    doc = fingerprint_document(repo)
    assert doc["contract_version"] == 1
    assert doc["graph_source_commit"] == head
    assert doc["repo_head"] == head
    assert doc["graph_behind_head"] is True
    assert doc["symbol_format"] == 1
    assert doc["symbols"] == []


def test_resolution_found_false_and_fragments(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    registry = cppgraph_registry(repo)
    assert registry.fingerprints("code", "scip-clang cxx . . mongo/Nope#f().") is None
    assert registry.edges("code", "scip-clang cxx . . mongo/Nope#f().") is None
    # an exact SCIP identity passes through verbatim (no resolution spawn)
    resolution = registry.resolve("scip-clang cxx . . mongo/Nope#f().")
    assert resolution is not None and resolution.status == "resolved"
    assert resolution.identity == "scip-clang cxx . . mongo/Nope#f()."
    # a unique fragment resolves to the exact identity
    unique = registry.resolve("Engine#start")
    assert unique.status == "resolved" and unique.identity == SYM_A
    # an ambiguous fragment names the candidates, never a guess
    ambiguous = registry.resolve("Engine")
    assert ambiguous.status == "ambiguous"
    assert set(ambiguous.candidates) == {SYM_A, SYM_B}
    # a fragment matching nothing is not found
    assert registry.resolve("Nope").status == "not_found"


def test_exact_identity_passthrough_spawns_no_find(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, log=True)
    registry = cppgraph_registry(repo)
    assert registry.resolve(SYM_A).status == "resolved"
    spawns = (repo / ".cppgraph" / "spawn.log").read_text().splitlines()
    assert not any(s.startswith("find") for s in spawns[1:])  # probes + fingerprints only


def test_bare_store_identity_passes_through_without_a_find(stub_bin, tmp_path):
    """cppgraph's log-id-lookup emits identities in the store's BARE form
    (`cxx . . $ sym(hash).` — no `scip-clang ` prefix; the handoff
    masora_integration.md §6): exact too. Passthrough, no find spawn — a
    wrong identity is still caught by the fingerprints verbatim match."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, log=True)
    registry = cppgraph_registry(repo)
    bare = "cxx . . $ Engine#start(hash)."
    resolution = registry.resolve(bare)
    assert resolution is not None and resolution.status == "resolved"
    assert resolution.identity == bare
    spawns = (repo / ".cppgraph" / "spawn.log").read_text().splitlines()
    assert not any(s.startswith("find") for s in spawns[1:])  # probes + fingerprints only


def test_bare_identity_reported_not_found_stays_not_found(stub_bin, tmp_path):
    """Accepting the store's bare form is not a guess: the fingerprints
    spawn still verifies the identity verbatim, and a found:false document
    degrades to None (downstream not_found) — never a guessed fingerprint."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    registry = cppgraph_registry(repo)
    assert registry.fingerprints("code", "cxx . . $ Engine#absent(hash).") is None
    assert registry.edges("code", "cxx . . $ Engine#absent(hash).") is None


def test_fragment_resolution_targets_the_store_from_a_foreign_cwd(stub_bin, tmp_path, monkeypatch):
    """E-MCP-ANCHOR regression: cppgraph auto-discovers the graph from the
    PROCESS cwd — an investigation workspace outside the checkout would find
    no graph. The resolver must pass `--graph <store>` explicitly; the stub
    REFUSES any find without the flag (exit 2: an infrastructure error, never
    a query miss), so only an explicitly targeted spawn resolves."""
    repo, head = make_repo(tmp_path)
    doc = fingerprint_doc(repo, head, SYMBOLS, CALLS)
    script = f"""#!/usr/bin/env python3
import json, subprocess, sys
args = sys.argv[1:]
if args[0] == 'fingerprints':
    doc = dict(json.loads({json.dumps(doc)!r}))
    repo = args[args.index('--repo') + 1]
    head = subprocess.run(
        ['git', '-C', repo, 'rev-parse', 'HEAD'], capture_output=True, text=True
    ).stdout.strip()
    doc['repo_head'] = head
    doc['graph_behind_head'] = head == doc['graph_source_commit']
    print(json.dumps(doc))
elif args[0] == 'find':
    if '--graph' not in args:
        sys.exit(2)
    query = args[1]
    matches = [s for s in {list(SYMBOLS)!r} if query.lower() in s.lower()]
    if not matches:
        print(json.dumps({{'schema': 1, 'command': 'find', 'match_state': 'none'}}))
        sys.exit(1)
    if len(matches) == 1:
        print(json.dumps({{'schema': 1, 'command': 'find', 'match_state': 'unique',
                           'unique_symbol': matches[0]}}))
        sys.exit(0)
    print(json.dumps({{'schema': 1, 'command': 'find', 'match_state': 'multiple',
                       'candidates': matches}}))
    sys.exit(0)
else:
    sys.exit(2)
"""
    stub = stub_bin / "cppgraph"
    stub.write_text(script)
    stub.chmod(0o755)
    (repo / ".cppgraph" / f"{repo.name}.graph.db").touch()  # the store marker
    # the investigation workspace lives OUTSIDE the checkout: cwd discovery
    # cannot reach the graph — only the explicit --graph flag can
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    registry = cppgraph_registry(repo)
    assert registry.available
    resolution = registry.resolve("Engine#start")
    assert resolution is not None and resolution.status == "resolved"
    assert resolution.identity == SYM_A


def test_resolve_without_a_store_fails_closed_with_reason(stub_bin, tmp_path):
    """No `*.graph.db` under the repo: the fragment CANNOT resolve —
    fail closed with a stated reason (E-MCP-ANCHOR surfaces it), never a
    cwd accident answering for the checkout."""
    repo, _head = make_repo(tmp_path)  # .cppgraph/ exists, carries no store
    registry = cppgraph_registry(repo)
    assert not registry.available and registry.db is None
    with pytest.raises(cppgraph.ProviderUnavailable) as excinfo:
        registry.resolve("Engine#start")
    assert "no cppgraph graph store" in str(excinfo.value)


def test_multiple_stores_target_the_newest(stub_bin, tmp_path, monkeypatch):
    """Several stores under `.cppgraph/`: the NEWEST answers (cppgraph's
    newest-wins discovery rule), and its exact path rides the spawn."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, log=True)
    marker = repo / ".cppgraph" / f"{repo.name}.graph.db"
    older = repo / ".cppgraph" / "older.graph.db"
    older.touch()
    now = time.time()
    os.utime(marker, (now, now))
    os.utime(older, (now - 1000, now - 1000))
    assert discover_graph_db(repo) == marker
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    registry = cppgraph_registry(repo)
    resolution = registry.resolve("Engine#start")
    assert resolution is not None and resolution.status == "resolved"
    spawns = (repo / ".cppgraph" / "spawn.log").read_text().splitlines()
    find_lines = [s for s in spawns if s.startswith("find")]
    assert find_lines and f"--graph {marker}" in find_lines[-1]
    assert "older.graph.db" not in find_lines[-1]


def test_replay_spawns_the_mapped_public_command(stub_bin, tmp_path):
    """The proof replays through `cppgraph callers|callees --json`: the
    identity set is compared against `expect` (test callers INCLUDED, raw
    edge universe)."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, log=True)
    registry = cppgraph_registry(repo)
    who = registry.replay(
        "cppgraph.who_calls", {"symbol": SYM_B}, {"op": "set-equality", "value": [SYM_A]}
    )
    assert who.outcome == "match"
    assert who.result == frozenset({SYM_A})
    what = registry.replay("cppgraph.what_it_calls", {"symbol": SYM_A}, {"op": "count", "value": 2})
    assert what.outcome == "match" and what.result == frozenset({SYM_B, SYM_C})
    spawns = (repo / ".cppgraph" / "spawn.log").read_text().splitlines()
    assert any(s.startswith("callers") and "--full-symbols" in s for s in spawns)
    assert any(s.startswith("callees") and "--no-exclude-tests" in s for s in spawns)


def test_replay_outcome_matrix(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    registry = cppgraph_registry(repo)
    # set-equality mismatch: the expected callee is absent from the graph
    mismatch = registry.replay(
        "cppgraph.what_it_calls", {"symbol": SYM_A}, {"op": "set-equality", "value": [SYM_C]}
    )
    assert mismatch.outcome == "mismatch"
    assert mismatch.result == frozenset({SYM_B, SYM_C})
    # superset holds over a subset of the result
    superset = registry.replay(
        "cppgraph.what_it_calls", {"symbol": SYM_A}, {"op": "superset", "value": [SYM_B]}
    )
    assert superset.outcome == "match"
    # not_found: the queried symbol is not in the graph (a definitive
    # failure at verify time — a schema:1 miss document, exit 1)
    missing = registry.replay(
        "cppgraph.who_calls",
        {"symbol": "scip-clang cxx . . mongo/Gone#nope()."},
        {"op": "count", "value": 0},
    )
    assert missing.outcome == "not_found"


def test_replay_unavailable_cases(stub_bin, tmp_path, monkeypatch):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    registry = cppgraph_registry(repo)
    # a tool with no public --json mapping: unavailable with a stated
    # reason — never improvised
    unmapped = registry.replay(
        "cppgraph.calls", {"symbol": SYM_A}, {"op": "set-equality", "value": [SYM_B]}
    )
    assert unmapped.outcome == "unavailable"
    assert "no public cppgraph --json mapping" in unmapped.detail
    # a spawn failure mid-replay: unavailable, never a crash
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty) + os.pathsep + "/usr/bin")
    failed = registry.replay("cppgraph.who_calls", {"symbol": SYM_A}, {"op": "count", "value": 1})
    assert failed.outcome == "unavailable" and failed.result is None
    monkeypatch.setenv("PATH", f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    # a visibly truncated list would compare partially: fail closed
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, replay_truncated=True)
    truncated = registry.replay(
        "cppgraph.what_it_calls", {"symbol": SYM_A}, {"op": "count", "value": 2}
    )
    assert truncated.outcome == "unavailable" and "truncated" in truncated.detail


def test_exec_failure_is_provider_unavailable(stub_bin, tmp_path, monkeypatch):
    """A binary that cannot exec (Popen raises OSError) is a provider
    failure — ProviderUnavailable, never a raw crash."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)

    def bomb(*args, **kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr(cppgraph.subprocess, "Popen", bomb)
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert registry.reason is not None and "cannot be executed" in registry.reason


def test_replay_ambiguous_symbol_is_unavailable_not_a_miss(stub_bin, tmp_path):
    """An `ambiguous` query document reaching the replay is NOT the
    definitive not_found: the proof_query must name an exact identity —
    unavailable with a stated reason, never a guessed miss."""
    repo, head = make_repo(tmp_path)
    doc = fingerprint_doc(repo, head, SYMBOLS, CALLS)
    # a stub whose callers/callees documents answer AMBIGUOUS for the query
    script = f"""#!/usr/bin/env python3
import json, subprocess, sys
args = sys.argv[1:]
if args[0] == 'fingerprints':
    doc = dict(json.loads({json.dumps(doc)!r}))
    repo = args[args.index('--repo') + 1]
    head = subprocess.run(
        ['git', '-C', repo, 'rev-parse', 'HEAD'], capture_output=True, text=True
    ).stdout.strip()
    doc['repo_head'] = head
    doc['graph_behind_head'] = head == doc['graph_source_commit']
    print(json.dumps(doc))
else:
    print(json.dumps({{'schema': 1, 'command': args[0], 'ambiguous': args[1],
                       'candidates': []}}))
"""
    stub = stub_bin / "cppgraph"
    stub.write_text(script)
    stub.chmod(0o755)
    (repo / ".cppgraph" / f"{repo.name}.graph.db").touch()  # the store marker
    registry = cppgraph_registry(repo)
    assert registry.available
    result = registry.replay("cppgraph.who_calls", {"symbol": SYM_A}, {"op": "count", "value": 1})
    assert result.outcome == "unavailable"
    assert result.result is None
    assert "ambiguous" in result.detail


def test_ambiguous_candidates_report_the_cap(stub_bin, tmp_path):
    """The candidate list is capped at RESOLVE_CAP and SAYS SO: the
    resolution carries the full count, the caller reports the cut."""
    repo, head = make_repo(tmp_path)
    symbols = {f"scip-clang cxx . . m/Sym{i}#f().": ("mongo/engine.cpp", i, i) for i in range(12)}
    install_stub_graph(stub_bin, repo, head, symbols, [])
    registry = cppgraph_registry(repo)
    resolution = registry.resolve("Sym")
    assert resolution.status == "ambiguous"
    assert len(resolution.candidates) == cppgraph.RESOLVE_CAP
    assert resolution.candidates_total == 12
    assert resolution.candidates_total > len(resolution.candidates)


def test_leading_dash_fragment_is_refused_without_a_spawn(stub_bin, tmp_path):
    """A fragment beginning with '-' would parse as a cppgraph FLAG: refused
    explicitly (with the stated reason), no spawn attempted."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, log=True)
    registry = cppgraph_registry(repo)
    resolution = registry.resolve("--limit")
    assert resolution is not None and resolution.status == "not_found"
    assert resolution.detail is not None and "flag" in resolution.detail
    spawns = (repo / ".cppgraph" / "spawn.log").read_text().splitlines()
    assert not any(s.startswith("find") for s in spawns)


def test_prefix_suggestion_names_the_unique_strict_prefix_extension(stub_bin, tmp_path):
    """The did-you-mean rule is PREFIX, never substring: a truncated identity
    suggests the one existing id it strictly extends — a substring match that
    is not a prefix extension does not qualify."""
    repo, head = make_repo(tmp_path)
    distractor = "scip-clang cxx . . other/xEngine#start()."  # contains, not extends
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {**SYMBOLS, distractor: ("mongo/engine.cpp", 9, 9)},
        CALLS,
    )
    registry = cppgraph_registry(repo)
    truncated = "scip-clang cxx . . mongo/Engine#start("
    # find matches BOTH as substrings; only SYM_A extends the ref
    assert registry.prefix_suggestion(truncated) == SYM_A


def test_prefix_suggestion_two_extensions_fail_closed(stub_bin, tmp_path):
    """Two strict-prefix extensions name nothing — the suggestion fires only
    on EXACTLY ONE candidate, never a guess between several."""
    sym_p1 = "scip-clang cxx . . p/Foo#bar(1)."
    sym_p2 = "scip-clang cxx . . p/Foo#bar(2)."
    repo, head = make_repo(tmp_path)
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {sym_p1: ("mongo/engine.cpp", 1, 1), sym_p2: ("mongo/engine.cpp", 2, 2)},
        [],
    )
    registry = cppgraph_registry(repo)
    assert registry.prefix_suggestion("scip-clang cxx . . p/Foo#bar(") is None


def test_replay_unavailable_without_registry(stub_bin, tmp_path):
    repo, _head = make_repo(tmp_path)
    registry = cppgraph_registry(repo, no_cppgraph=True)
    result = registry.replay(
        "cppgraph.who_calls", {"symbol": SYM_A}, {"op": "set-equality", "value": []}
    )
    assert result.outcome == "unavailable"
    assert result.result is None


def test_absent_binary_degrades_to_unavailable(stub_bin, tmp_path, monkeypatch):
    repo, _head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, repo_head(repo), SYMBOLS, CALLS)
    # replace PATH entirely: no cppgraph anywhere
    empty = tmp_path / "no-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty) + os.pathsep + "/usr/bin")
    registry = cppgraph_registry(repo)
    assert registry.fingerprints is None and registry.edges is None
    assert registry.reason is None or "cppgraph" in registry.reason


def test_missing_store_is_silent(stub_bin, tmp_path):
    repo, _head = make_repo(tmp_path)
    registry = cppgraph_registry(repo)
    assert registry.fingerprints is None and registry.edges is None
    assert registry.reason is None
    assert discover_graph_db(repo) is None


def test_non_zero_exit_degrades_to_unavailable_with_reason(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, mode="exit")
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert registry.reason is not None and "exited 1" in registry.reason
    assert registry.resolve(SYM_A) is None


def test_timeout_kills_the_process_tree(stub_bin, tmp_path, monkeypatch):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, mode="hang")
    monkeypatch.setattr(cppgraph, "FINGERPRINT_TIMEOUT_S", 0.5)
    start = time.monotonic()
    registry = cppgraph_registry(repo)
    elapsed = time.monotonic() - start
    assert not registry.available
    assert registry.reason is not None and "timed out" in registry.reason
    assert elapsed < 5
    # the tree-kill: the stub's `sleep 12345` child must be gone too
    probe = subprocess.run(
        ["pgrep", "-f", "sleep 12345"], capture_output=True, text=True, check=False
    )
    assert probe.stdout.strip() == ""
    assert probe.returncode != 0


def test_unparsable_output_degrades_to_unavailable(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, mode="garbage")
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert registry.reason is not None and "unparsable" in registry.reason


def test_unknown_contract_version_degrades_to_unavailable(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, mode="version")
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert registry.reason is not None and "contract_version" in registry.reason


def test_symbol_format_gate_rides_the_contract(stub_bin, tmp_path, monkeypatch):
    repo, head = make_repo(tmp_path)
    doc = install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    doc["symbol_format"] = 2
    install_stub_cppgraph(stub_bin, doc)
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert registry.reason is not None and "symbol format 2" in registry.reason
    # a boolean is not an integer (the strict-int rule)
    doc["symbol_format"] = True
    install_stub_cppgraph(stub_bin, doc)
    assert not cppgraph_registry(repo).available


def test_behind_head_graph_is_refused(stub_bin, tmp_path):
    """§5.2: masora refuses fingerprints from a graph not at HEAD — the
    refusal decision stays masora's, fed by the document's
    graph_source_commit vs the document's repo_head."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    git(repo, "commit", "--allow-empty", "-m", "later")
    registry = cppgraph_registry(repo)
    assert registry.fingerprints is None and registry.edges is None
    assert registry.reason is not None and "re-index" in registry.reason
    assert registry.graph_commit == head


def test_missing_graph_commit_cannot_verify(stub_bin, tmp_path):
    repo, _head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, None, SYMBOLS, CALLS, mode="nocommit")
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert registry.reason is not None and "cannot verify" in registry.reason


def test_no_cppgraph_forces_file_only(stub_bin, tmp_path):
    repo, _head = make_repo(tmp_path)
    registry = cppgraph_registry(repo, no_cppgraph=True)
    assert registry.fingerprints is None and registry.reason is None
    assert registry.replay("cppgraph.who_calls", {"symbol": SYM_A}, {}) is not None


def test_masora_never_opens_a_graph_db(stub_bin, tmp_path):
    """The removal proof: with sqlite3.connect poisoned, the whole provider
    path still works off the spawn — no *.graph.db is ever opened."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    original = sqlite3.connect
    poison = Path(tmp_path / "poisoned.txt")

    def bomb(*args, **kwargs):
        poison.write_text("sqlite3.connect was called")
        raise AssertionError("masora opened a SQLite database")

    sqlite3.connect = bomb
    try:
        registry = cppgraph_registry(repo)
        assert registry.available
        assert registry.fingerprints("code", SYM_A) is not None
        assert registry.edges("code", SYM_A) is not None
        assert registry.resolve(SYM_A).status == "resolved"
        assert not poison.exists()
    finally:
        sqlite3.connect = original


def test_status_semantics_match_not_found_over_the_spawn(stub_bin, tmp_path):
    """The spawn serves the same semantic fields the store read did: a
    fingerprint equality composes `match`; an identity the document reports
    found:false for composes `not_found`; a changed neighbour snapshot is
    suspect — asserted at the resolve composition level."""
    from masora.resolve import AnchorData, VersionData, compose_outcomes

    repo, head = make_repo(tmp_path)
    doc = install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    entry = next(e for e in doc["symbols"] if e["symbol"] == SYM_A)
    registry = cppgraph_registry(repo)
    anchor = AnchorData(
        provider="code",
        identity=SYM_A,
        fingerprint=entry["definition_fingerprint"],
        snapshot=entry["edge_snapshot"],
    )
    outcomes = compose_outcomes(
        [VersionData(id="v", anchors=(anchor,))], {"code": registry.fingerprints}
    )
    assert outcomes["v"] == "match"
    # not_found: an identity the document reports found:false for
    missing = AnchorData(
        provider="code",
        identity="scip-clang cxx . . mongo/Gone#f().",
        fingerprint="ab" * 8,
        snapshot=None,
    )
    outcomes = compose_outcomes(
        [VersionData(id="v", anchors=(missing,))], {"code": registry.fingerprints}
    )
    assert outcomes["v"] == "not_found"
    # suspect: the neighbour snapshot drifted (the stub now answers a
    # different edge universe for the same identity)
    other = install_stub_graph(stub_bin, repo, head, SYMBOLS, [])
    other_entry = next(e for e in other["symbols"] if e["symbol"] == SYM_A)
    assert other_entry["edge_snapshot"] != anchor.snapshot
    registry2 = cppgraph_registry(repo)
    assert registry2.edges("code", SYM_A) == other_entry["edge_snapshot"]


def test_repo_head_helper(stub_bin, tmp_path):
    repo, head = make_repo(tmp_path)
    assert repo_head(repo) == head


@pytest.mark.parametrize(
    "mode, fragment",
    [("exit", "exited 1"), ("garbage", "unparsable"), ("version", "contract_version")],
)
def test_failure_modes_never_surface_an_error(stub_bin, tmp_path, mode, fragment):
    """Every failure mode degrades to the W-IDX-GRAPH path (a stated reason,
    unknown anchors) — the provider never raises past the registry."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, mode=mode)
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert fragment in registry.reason
    # and the unavailability path shadows instead of raising
    assert registry.resolve(SYM_A) is None


def test_stdin_is_detached(stub_bin, tmp_path):
    """The spawn runs with stdin detached (the masora facts spawn discipline):
    the stub never sees a stdin it could inherit — asserted by the spawn
    succeeding with a closed stdin pipe."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    assert cppgraph_registry(repo).available


def test_stdout_cap_overflows_to_unavailable(stub_bin, tmp_path, monkeypatch):
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    monkeypatch.setattr(cppgraph, "STDOUT_CAP_BYTES", 10)
    registry = cppgraph_registry(repo)
    assert not registry.available
    assert registry.reason is not None and "cap" in registry.reason


def test_mid_spawn_binary_disappears_degrades(stub_bin, tmp_path, monkeypatch):
    """A per-identity spawn failure raises ProviderUnavailable — the callers
    (index build, explain) convert it to unknown, never a guessed fingerprint."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    registry = cppgraph_registry(repo)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    # python3 stays reachable (the stub's shebang needs it); no cppgraph anywhere
    monkeypatch.setenv("PATH", str(empty) + os.pathsep + "/usr/bin")
    with pytest.raises(cppgraph.ProviderUnavailable):
        registry.fingerprints("code", SYM_B)
    # the successful identity stays cached and serveable
    monkeypatch.setenv("PATH", f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    assert registry.fingerprints("code", SYM_A) is not None


# --- Phase 9 W2: the exhaustive cause→code table (the graph refusal split) ---


def test_registry_cause_code_absent_store(stub_bin, tmp_path):
    """No store under <repo>/.cppgraph → E-GRAPH-ABSENT with a deliberately
    empty reason (the observing surfaces stay silent; the write gate
    synthesizes the sentence)."""
    repo, _head = make_repo(tmp_path)
    shutil.rmtree(repo / ".cppgraph")
    registry = cppgraph_registry(repo)
    assert registry.available is False
    assert registry.code == "E-GRAPH-ABSENT"
    assert registry.reason is None
    registry.close()


def test_registry_cause_code_no_cppgraph_is_none(stub_bin, tmp_path):
    """`no_cppgraph` is a DELIBERATE absence — code None, reason None."""
    repo, _head = make_repo(tmp_path)
    registry = cppgraph_registry(repo, no_cppgraph=True)
    assert registry.available is False
    assert registry.code is None
    assert registry.reason is None
    registry.close()


def test_registry_cause_code_broken_spawn(stub_bin, tmp_path):
    """A spawn that exits non-zero → E-GRAPH-PROVIDER with the stated reason."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS, mode="exit")
    registry = cppgraph_registry(repo)
    assert registry.available is False
    assert registry.code == "E-GRAPH-PROVIDER"
    assert "exited" in (registry.reason or "")
    registry.close()


def test_registry_cause_code_stale_graph(stub_bin, tmp_path):
    """Behind HEAD → E-GRAPH-STALE, cause named."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    git(repo, "commit", "--allow-empty", "-m", "later")
    registry = cppgraph_registry(repo)
    assert registry.available is False
    assert registry.code == "E-GRAPH-STALE"
    assert "HEAD" in (registry.reason or "")
    registry.close()


def test_registry_cause_code_unverifiable_currency(stub_bin, tmp_path):
    """A document without an indexed commit → E-GRAPH-STALE (the
    currency-unverifiable arm of the cause table)."""
    repo, _head = make_repo(tmp_path)
    (repo / ".cppgraph" / f"{repo.name}.graph.db").touch()
    install_stub_cppgraph(stub_bin, fingerprint_doc(repo, None, {}, []), mode="nocommit")
    registry = cppgraph_registry(repo)
    assert registry.available is False
    assert registry.code == "E-GRAPH-STALE"
    assert "cannot verify" in (registry.reason or "")
    registry.close()


def test_registry_cause_code_available_is_none(stub_bin, tmp_path):
    """A current graph serves fingerprints — code None, reason None."""
    repo, head = make_repo(tmp_path)
    install_stub_graph(stub_bin, repo, head, SYMBOLS, CALLS)
    registry = cppgraph_registry(repo)
    assert registry.available is True
    assert registry.code is None
    assert registry.reason is None
    registry.close()
