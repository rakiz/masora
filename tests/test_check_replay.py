"""CLI-level tests for the check-side structural-proof replay pass
(DESIGN-replay-recheck-same-as.md §2.3(b), Wave 2).

Every test drives `masora check` through `masora.cli.main` over a real base +
a real git checkout with a fixture cppgraph store at HEAD. The invariants
pinned: replay runs by default when a graph is discovered (owner decision
§6.7) and only after `check_base` completes with zero errors; a definitive
mismatch/not_found warns `W-REPLAY-MISMATCH` — WARNING ONLY, statuses stay as
authored; `--no-replay` opts out (the pass-level `W-REPLAY` fires instead); a
forced `--replay` with no discoverable store is an error; `check_base` itself
stays provider-free (sync/gc paths unchanged).
"""

from __future__ import annotations

import contextlib
import inspect
import io
import sqlite3
import subprocess
from pathlib import Path

import pytest
from helpers import SHA, make_claim, make_verify, write_event, write_graph_db

from masora.checker import check_base
from masora.cli import main
from masora.providers import CppgraphRegistry
from masora.sync import git_env

SYM_A = "scip-clang cxx . . mongo/Engine#start()."
SYM_B = "scip-clang cxx . . mongo/Engine#stop()."
SYM_C = "scip-clang cxx . . mongo/Util#tick()."

ULID_CLAIM = "01J8Z3K0000000000000000007"
ULID_VERIFY = "01J8Z3K0000000000000000008"


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
        env=git_env(),
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def proof_query(symbol: str = SYM_A, value=None, tool: str = "cppgraph.what_it_calls") -> dict:
    return {
        "tool": tool,
        "args": {"symbol": symbol},
        "expect": {"op": "set-equality", "value": [SYM_B, SYM_C] if value is None else value},
        "provider_version": "cppgraph 0.1.0",
    }


@pytest.fixture
def graph_repo(tmp_path: Path):
    """A git checkout with a fixture cppgraph store at HEAD (schema v5)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Masora Test")
    git(repo, "config", "user.email", "masora@example.invalid")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "src", "--allow-empty")
    head = git(repo, "rev-parse", "HEAD")
    write_graph_db(
        repo / ".cppgraph" / "repo.graph.db",
        commit=head,
        symbols={
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        calls=[(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    return repo, head


@pytest.fixture
def structural_base(tmp_path: Path):
    """A base holding one structural claim (matching proof_query) + verify."""
    base = tmp_path / "base"
    base.mkdir()
    (base / "base.toml").write_text('name = "test-base"\n', encoding="utf-8")
    write_event(base, f"2026-09/graph/{ULID_CLAIM}.claim.md", structural_claim())
    write_event(
        base,
        f"2026-09/graph/{ULID_VERIFY}.verify.md",
        make_verify(ULID_VERIFY, ULID_CLAIM, ULID_CLAIM),
    )
    return base


def structural_claim(**overrides) -> dict:
    overrides.setdefault("proof_query", proof_query())
    return make_claim(ULID_CLAIM, **{"class": "structural"}, **overrides)


def run_check(base: Path, *extra: str, monkeypatch) -> tuple[int, str]:
    monkeypatch.chdir(Path("/tmp"))  # hermetic: no accidental cwd graph store
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(["check", str(base), *extra])
    return code, out.getvalue()


def test_check_replay_mismatch_warns_warning_only(graph_repo, structural_base, monkeypatch):
    """The recorded expect does not match the graph's edge universe →
    W-REPLAY-MISMATCH, and the pass-level W-REPLAY is gone. Warning only:
    exit 2, the envelope's status line is untouched."""
    repo, _head = graph_repo
    write_event(
        structural_base,
        f"2026-09/graph/{ULID_CLAIM}.claim.md",
        structural_claim(proof_query=proof_query(value=[SYM_B])),
    )
    code, out = run_check(structural_base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 2
    assert "warning W-REPLAY-MISMATCH" in out
    assert "W-REPLAY:" not in out
    assert "expected set-equality" in out and SYM_B in out  # the expected-vs-got diff
    assert "statuses stay as authored" in out
    assert "verification: verified" in out  # the authored status never moves


def test_check_replay_match_is_silent(graph_repo, structural_base, monkeypatch):
    """A matching proof: no diagnostic at all, `proof replay: match`, exit 0."""
    repo, head = graph_repo
    code, out = run_check(structural_base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 0
    assert "W-REPLAY" not in out
    assert "proof replay: match" in out
    assert "clean: no errors, no warnings" in out
    assert "replay pass: 1 structural proof(s) evaluated against" in out
    assert head[:12] in out


def test_check_no_replay_opts_out(graph_repo, structural_base, monkeypatch):
    """--no-replay skips the pass: the pass-level W-REPLAY fires as before,
    never a mismatch warning."""
    repo, _head = graph_repo
    write_event(
        structural_base,
        f"2026-09/graph/{ULID_CLAIM}.claim.md",
        structural_claim(proof_query=proof_query(value=[SYM_B])),
    )
    code, out = run_check(
        structural_base, "--repo", str(repo), "--no-replay", monkeypatch=monkeypatch
    )
    assert code == 2
    assert "warning W-REPLAY:" in out
    assert "W-REPLAY-MISMATCH" not in out
    assert "proof replay: unknown (provider not wired)" in out


def test_check_without_repo_keeps_standalone_warning(graph_repo, structural_base, monkeypatch):
    """No --repo (and a cwd with no graph store): the pass is skipped and
    W-REPLAY fires as today."""
    code, out = run_check(structural_base, monkeypatch=monkeypatch)
    assert code == 2
    assert "warning W-REPLAY:" in out
    assert "W-REPLAY-MISMATCH" not in out


def test_check_replay_forced_without_graph_store_errors(structural_base, tmp_path, monkeypatch):
    """--replay is a force-on: no discoverable store is a hard error."""
    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir()
    code, out = run_check(
        structural_base, "--repo", str(empty_repo), "--replay", monkeypatch=monkeypatch
    )
    assert code == 1
    assert "E-REPLAY-NO-PROVIDER" in out


def test_replay_flag_requires_repo(structural_base, monkeypatch):
    """Design §2.3(b): --repo is required with --replay — the forced-on pass
    never guesses which checkout's graph store must answer (argparse refusal)."""
    with pytest.raises(SystemExit):
        run_check(structural_base, "--replay", monkeypatch=monkeypatch)


def test_check_unavailable_store_warns_w_replay_per_claim(graph_repo, structural_base, monkeypatch):
    """A store present but behind HEAD: the pass runs and every audited claim
    reports W-REPLAY (outcome unknown) — never a silent pass, never a guess."""
    repo, _head = graph_repo
    write_graph_db(
        repo / ".cppgraph" / "stale.graph.db",
        commit=SHA,  # not the checkout's HEAD
        symbols={SYM_A: ("engine.cpp", 1, 4), SYM_B: ("engine.cpp", 5, 6)},
        calls=[(SYM_A, SYM_B)],
    )
    code, out = run_check(structural_base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 2
    assert "warning W-REPLAY:" in out and "could not evaluate" in out
    assert "W-REPLAY-MISMATCH" not in out
    assert "proof replay: unknown" in out


def test_check_unsupported_tool_warns_w_replay(graph_repo, structural_base, monkeypatch):
    """A registered-prefix tool outside the replay whitelist (legacy
    `cppgraph.calls`): W-REPLAY with the honest two-step wording."""
    repo, _head = graph_repo
    write_event(
        structural_base,
        f"2026-09/graph/{ULID_CLAIM}.claim.md",
        structural_claim(proof_query=proof_query(tool="cppgraph.calls")),
    )
    code, out = run_check(structural_base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 2
    assert "warning W-REPLAY:" in out and "not a query this provider replays" in out
    assert "W-REPLAY-MISMATCH" not in out


def test_replay_pass_runs_only_after_zero_errors(graph_repo, structural_base, monkeypatch):
    """A broken tree is never replay-audited: the check errors stand and no
    replay warnings are added (the pass runs after check_base, errors first)."""
    repo, _head = graph_repo
    write_event(
        structural_base,
        f"2026-09/graph/{ULID_CLAIM}.claim.md",
        structural_claim(proof_query=proof_query(value=[SYM_B])),
    )
    # Break the tree: a second event file with the SAME id (E-DUP-ID).
    write_event(
        structural_base,
        f"2026-09/other/{ULID_VERIFY}.verify.md",
        make_verify(ULID_VERIFY, ULID_CLAIM, ULID_CLAIM),
    )
    code, out = run_check(structural_base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 1
    assert "E-DUP-ID" in out
    assert "W-REPLAY-MISMATCH" not in out


def test_check_base_stays_provider_free(graph_repo, structural_base):
    """The shared whole-tree validation never gains a provider seam: its
    signature takes only the base directory, and its behavior on a structural
    base is unchanged (the pass-level W-REPLAY) even with a graph store next
    to the checkout — sync/gc/compact/index keep calling it untouched."""
    _repo, _head = graph_repo  # a graph store exists next to the checkout
    params = inspect.signature(check_base).parameters
    assert list(params) == ["base_dir"]
    result = check_base(structural_base)
    assert [d.code for d in result.diags] == ["W-REPLAY"]
    assert result.exit_code() == 2
    assert result.structural_claims[0].lineage == ULID_CLAIM


def test_check_replay_not_found_is_definitive_mismatch_warning(
    graph_repo, structural_base, monkeypatch
):
    """A proof_query whose symbol is absent from the store: definitive
    not_found → W-REPLAY-MISMATCH (the recorded proof no longer replays)."""
    repo, _head = graph_repo
    write_event(
        structural_base,
        f"2026-09/graph/{ULID_CLAIM}.claim.md",
        structural_claim(proof_query=proof_query(symbol="scip-clang cxx . . mongo/Gone#nope().")),
    )
    code, out = run_check(structural_base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 2
    assert "warning W-REPLAY-MISMATCH" in out and "not_found" in out


def test_replay_reads_store_directly_uncapped(graph_repo, structural_base, monkeypatch):
    """The replayed result is the raw store edge universe (uncapped, test
    callers included): a who_calls proof over 11 callers matches exactly —
    the MCP tools' caps/defaults would have diverged."""
    repo, _head = graph_repo
    conn = sqlite3.connect(repo / ".cppgraph" / "repo.graph.db")
    sym_rows = conn.execute("SELECT id, symbol FROM symbols").fetchall()
    a_id = next(i for i, s in sym_rows if s == SYM_B)
    for n in range(10):
        conn.execute(
            "INSERT INTO symbols (id, symbol) VALUES (?, ?)",
            (100 + n, f"scip-clang cxx . . m/X#{n}()."),
        )
        conn.execute(
            "INSERT INTO edges (kind, src_id, dst_id) VALUES ('calls', ?, ?)", (100 + n, a_id)
        )
    conn.commit()
    conn.close()
    # The store must sit AT the checkout HEAD (the replay freshness gate), so
    # rewrite it with the extra edges after the extra commit.
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "more callers", "--allow-empty")
    new_head = git(repo, "rev-parse", "HEAD")
    write_graph_db(
        repo / ".cppgraph" / "repo.graph.db",
        commit=new_head,
        symbols={SYM_A: ("e.cpp", 1, 4), SYM_B: ("e.cpp", 5, 6), SYM_C: ("e.cpp", 7, 8)}
        | {f"scip-clang cxx . . m/X#{n}().": ("e.cpp", 20 + n, 20 + n) for n in range(10)},
        calls=[(SYM_A, SYM_B), (SYM_A, SYM_C)]
        + [(f"scip-clang cxx . . m/X#{n}().", SYM_B) for n in range(10)],
    )
    write_event(
        structural_base,
        f"2026-09/graph/{ULID_CLAIM}.claim.md",
        structural_claim(
            proof_query={
                "tool": "cppgraph.who_calls",
                "args": {"symbol": SYM_B},
                "expect": {
                    "op": "set-equality",
                    "value": [SYM_A] + [f"scip-clang cxx . . m/X#{n}()." for n in range(10)],
                },
                "provider_version": "cppgraph 0.1.0",
            }
        ),
    )
    code, out = run_check(structural_base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 0
    assert "proof replay: match" in out


def test_sync_gc_compact_never_replay(structural_base, tmp_path, monkeypatch):
    """Design §2.3(b)/(c): the shared whole-tree paths NEVER replay — sync's
    gate (provider-free, fast, rebuild-determinism SPEC.md:46), gc and
    compact all run their check_base passes over a base with structural
    claims while a graph store sits next to the checkout, and the replay
    entry point is never invoked. Only the `masora check` CLI pass replays.
    """
    # A publishable base: git repo with a bare origin, everything committed
    # and pushed — sync's plan mode reaches its local check gate cleanly.
    base = structural_base
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)],
        capture_output=True,
        check=True,
        env=git_env(),
    )
    git(base, "init", "-b", "main")
    git(base, "config", "user.name", "Masora Test")
    git(base, "config", "user.email", "masora@example.invalid")
    git(base, "remote", "add", "origin", str(origin))
    git(base, "add", "-A")
    git(base, "commit", "-m", "structural claim")
    git(base, "push", "origin", "main")
    # A discovered store next to the checkout — replay remains reachable ONLY
    # through the check pass, so any call here is a boundary violation.
    graph_repo = tmp_path / "repo"
    (graph_repo / ".cppgraph").mkdir(parents=True)
    write_graph_db(
        graph_repo / ".cppgraph" / "repo.graph.db",
        symbols={SYM_A: ("e.cpp", 1, 4), SYM_B: ("e.cpp", 5, 6), SYM_C: ("e.cpp", 7, 8)},
        calls=[(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    monkeypatch.chdir(graph_repo)

    calls: list[str] = []
    original = CppgraphRegistry.replay

    def spy(self, tool, args, expect):
        calls.append(tool)
        return original(self, tool, args, expect)

    monkeypatch.setattr(CppgraphRegistry, "replay", spy)
    import contextlib
    import io

    for argv in (
        ["sync", str(base)],  # plan mode: exit 3
        ["gc", str(base), "--lineage", ULID_CLAIM],  # plan mode: exit 3
        ["compact", str(base)],  # plan mode: exit 3
    ):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(argv)
        # Plan modes exit 3; an empty pending set with ride-along check
        # warnings (the pass-level W-REPLAY) exits 2.
        assert code in (0, 2, 3), (argv, code, out.getvalue())
    assert calls == []


def test_check_with_graph_and_zero_structural_claims_prints_replay_line(
    graph_repo, tmp_path, monkeypatch
):
    """With a discovered store the pass runs even over a semantic-only base:
    the summary says 0 proofs evaluated — never the false 'no anchor provider
    wired' standalone line."""
    base = tmp_path / "semantic-base"
    base.mkdir()
    (base / "base.toml").write_text('name = "test-base"\n', encoding="utf-8")
    write_event(base, "2026-09/x/01J8Z3K0000000000000000007.claim.md", make_claim(ULID_CLAIM))
    write_event(
        base,
        "2026-09/x/01J8Z3K0000000000000000008.verify.md",
        make_verify(ULID_VERIFY, ULID_CLAIM, ULID_CLAIM),
    )
    repo, _head = graph_repo
    code, out = run_check(base, "--repo", str(repo), monkeypatch=monkeypatch)
    assert code == 0
    assert "replay pass: 0 structural proof(s) evaluated" in out
    assert "standalone mode" not in out
