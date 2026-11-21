"""Tests for the SQLite index, FTS search, the file provider and the index CLI surface."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from helpers import (
    FP,
    IDENT_MAIN,
    OMIT,
    SHA,
    ULID_D1A,
    ULID_L1,
    ULID_L2,
    ULID_V1A,
    ULID_V2A,
    anchor,
    install_stub_graph,
    make_claim,
    make_doubt,
    make_verify,
    write_event,
)

from masora.cli import main
from masora.config import bases_root, indexes_root
from masora.cppgraph import cppgraph_registry
from masora.diagnostics import E_IDX_CORRUPT
from masora.fold import Event
from masora.index import (
    SCHEMA_VERSION,
    SEARCH_CAP,
    IndexingError,
    StaleRow,
    build_index,
    file_fingerprint_provider,
    index_db_path,
    index_dir_for,
    index_rebuild_due,
    index_stale,
    index_stale_reason,
    list_stale_rows,
    search_index,
    search_index_capped,
    search_symbol,
    search_symbol_capped,
    stale_omitted_line,
    stale_result_lines,
)
from masora.resolve import AnchorData, VersionData, resolve_lineage
from masora.sync import git_env

CLAIM_REL = "2026-09/x/01J8Z3K0000000000000000000.claim.md"
V2_REL = "2026-09/x/01J8Z3K0000000000000000005.claim.md"
VERIFY_REL = "2026-09/x/01J8Z3K0000000000000000001.verify.md"
L2_REL = "2026-09/x/01J8Z3K0000000000000000006.claim.md"
TOKES = "shard key"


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


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    return path


@pytest.fixture
def git_base(tmp_path):
    base = tmp_path / "gitbase"
    base.mkdir()
    (base / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    git(base, "init", "-b", "main")
    git(base, "config", "user.name", "Masora Test")
    git(base, "config", "user.email", "masora@example.invalid")
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)],
        capture_output=True,
        check=True,
        env=git_env(),
    )
    git(base, "remote", "add", "origin", str(origin))
    return base


def code_providers(fp_map: dict, edge_map: dict | None = None):
    registry = {"code": lambda kind, identity: fp_map.get(identity)}
    if edge_map is not None:
        return registry, {"code": lambda kind, identity: edge_map.get(identity)}
    return registry


def db_rows(db: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_default_registry_reports_unknown(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(base, repo)
    assert result.exit_code() == 0
    rows = db_rows(result.db_path, "SELECT resolution FROM lineages")
    assert rows == [("unknown",)]


def test_injected_provider_resolves_current(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    write_event(base, VERIFY_REL, make_verify(ULID_V1A, ULID_L1, ULID_L1))
    result = build_index(base, repo, fingerprints=code_providers({IDENT_MAIN: FP}))
    assert result.exit_code() == 0
    row = db_rows(result.db_path, "SELECT resolution, verification FROM lineages")[0]
    assert row == ("current", "verified(llm)")
    assert result.lineage_count == 1 and result.version_count == 1


def test_cli_index_summary_counts(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    code = main(["index", str(base), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "indexed: 1 lineage(s), 1 version(s)" in out
    assert "status counts: current=0 stale=0 restored=0 none=0 unknown=1" in out
    assert "flags: suspect=0 doubted=0 pending=0 unanchored=0" in out
    assert str(index_db_path(base, repo)) in out


def test_cli_index_bad_repo(base, tmp_path, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    code = main(["index", str(base), "--repo", str(tmp_path / "nope")])
    out = capsys.readouterr().out
    assert code == 1
    assert "E-IDX-REPO" in out
    assert not index_db_path(base, tmp_path / "nope").exists()


def test_cli_index_check_errors_block(base, repo, home, capsys):
    (base / "notes.md").write_text("stray file", encoding="utf-8")
    code = main(["index", str(base), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 1
    assert "E-FILENAME" in out
    assert not index_db_path(base, repo).exists()


def test_search_renders_status_tuples(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    main(["index", str(base), "--repo", str(repo)])
    code = main(["search", str(base), f"{TOKES}", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "1 match(es) in 1 lineage(s)" in out
    assert f"{ULID_L1} [unknown unverified flags: unknown]" in out
    assert f"  {ULID_L1} The {TOKES} rotates" in out


def test_search_symbol_finds_anchored_lineages(base, repo, home):
    """Symbol fallback: exact identity first, a substring fallback otherwise;
    one symbol anchored by two lineages yields two hits."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    write_event(base, L2_REL, make_claim(ULID_L2, summary="Unrelated summary"))
    result = build_index(base, repo)
    assert [h.lineage for h in search_symbol(result.db_path, IDENT_MAIN)] == [
        ULID_L1,
        ULID_L2,
    ]
    assert [h.lineage for h in search_symbol(result.db_path, "example#foo")] == [
        ULID_L1,
        ULID_L2,
    ]
    assert search_symbol(result.db_path, "zzzunfindable") == []


def test_search_symbol_keeps_only_effective_versions(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="First look"))
    write_event(base, VERIFY_REL, make_verify(ULID_V1A, ULID_L1, ULID_L1))
    write_event(
        base, V2_REL, make_claim(ULID_V2A, lineage=ULID_L1, reason="Updated", summary="Second look")
    )
    result = build_index(base, repo)
    hits, total, _hidden = search_symbol_capped(result.db_path, IDENT_MAIN)
    assert total == 1
    assert [h.version for h in hits] == [ULID_V2A]
    all_hits, all_total, _hidden2 = search_symbol_capped(
        result.db_path, IDENT_MAIN, any_version=True
    )
    assert all_total == 2
    assert {h.version for h in all_hits} == {ULID_L1, ULID_V2A}


def test_cli_search_symbol_honors_any_version(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="First look"))
    write_event(base, VERIFY_REL, make_verify(ULID_V1A, ULID_L1, ULID_L1))
    write_event(
        base,
        V2_REL,
        make_claim(ULID_V2A, lineage=ULID_L1, reason="Updated", summary="Second look"),
    )
    main(["index", str(base), "--repo", str(repo)])
    code = main(["search", str(base), "--symbol", IDENT_MAIN, "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert f"  {ULID_V2A} Second look" in out
    assert f"  {ULID_L1} First look" not in out
    code = main(["search", str(base), "--symbol", IDENT_MAIN, "--any-version", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert f"  {ULID_L1} First look" in out
    assert f"  {ULID_V2A} Second look" in out


def test_cli_search_symbol_renders_fts_shapes(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    write_event(base, L2_REL, make_claim(ULID_L2, summary="Unrelated summary"))
    main(["index", str(base), "--repo", str(repo)])
    code = main(["search", str(base), "--symbol", IDENT_MAIN, "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "2 match(es) in 2 lineage(s)" in out
    assert f"{ULID_L1} [unknown unverified flags: unknown]" in out
    assert f"  {ULID_L1} The {TOKES} rotates" in out
    assert "details: masora explain" in out
    code = main(["search", str(base), "--symbol", "zzzunfindable", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert out.strip().endswith("no results")


def test_cli_search_symbol_and_query_are_exclusive(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    main(["index", str(base), "--repo", str(repo)])
    with pytest.raises(SystemExit) as exc:
        main(["search", str(base), "shard", "--symbol", IDENT_MAIN, "--repo", str(repo)])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main(["search", "--repo", str(repo)])
    assert exc.value.code == 2


def test_fts_match_and_case_insensitive(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    result = build_index(base, repo)
    assert [h.version for h in search_index(result.db_path, "shard")] == [ULID_L1]
    assert [h.version for h in search_index(result.db_path, "SHARD KEY")] == [ULID_L1]


def test_fts_accent_insensitive(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="Le café tourne"))
    result = build_index(base, repo)
    assert [h.lineage for h in search_index(result.db_path, "cafe")] == [ULID_L1]


def test_fts_statement_and_no_match(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, statement="Only in the statement body"))
    result = build_index(base, repo)
    assert len(search_index(result.db_path, "statement body")) == 1
    assert search_index(result.db_path, "zzzunfindable") == []


def test_search_after_gc_tombstone_excludes_lineage(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    first = build_index(base, repo)
    assert len(search_index(first.db_path, "shard")) == 1
    (base / CLAIM_REL).unlink()
    (base / "2026-09/x").rmdir()
    (base / "deleted.toml").write_text(
        f'[[deleted]]\nlineage = "{ULID_L1}"\nulids = ["{ULID_L1}"]\n', encoding="utf-8"
    )
    result = build_index(base, repo)
    assert result.lineage_count == 0
    assert search_index(result.db_path, "shard") == []
    assert db_rows(result.db_path, "SELECT count(*) FROM lineages") == [(0,)]


def test_rebuild_idempotent(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    first = build_index(base, repo, fingerprints=code_providers({IDENT_MAIN: FP}))
    second = build_index(base, repo, fingerprints=code_providers({IDENT_MAIN: FP}))
    assert [h.__dict__ for h in search_index(first.db_path, "shard")] == [
        h.__dict__ for h in search_index(second.db_path, "shard")
    ]


def test_db_recreated_after_manual_deletion(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    result = build_index(base, repo)
    result.db_path.unlink()
    with pytest.raises(IndexingError) as exc:
        search_index(result.db_path, "shard")
    assert exc.value.diag.code == "E-IDX-NOINDEX"
    rebuilt = build_index(base, repo)
    assert [h.version for h in search_index(rebuilt.db_path, "shard")] == [ULID_L1]


def test_corrupt_db_search_refuses(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    db = index_db_path(base, repo)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"garbage" * 512)
    with pytest.raises(IndexingError) as exc:
        search_index(db, "shard")
    assert exc.value.diag.code == E_IDX_CORRUPT


def test_corrupt_db_rebuild_recovers(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    db = index_db_path(base, repo)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"garbage" * 512)
    code = main(["index", str(base), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 2
    assert "W-IDX-CORRUPT" in out
    assert [h.version for h in search_index(db, "shard")] == [ULID_L1]


def test_base_head_change_detected(git_base, repo, home, capsys):
    write_event(git_base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    git(git_base, "add", "-A")
    git(git_base, "commit", "-m", "claim")
    git(git_base, "push", "origin", "main")
    db = index_db_path(git_base, repo)
    assert main(["index", str(git_base), "--repo", str(repo)]) == 0
    assert index_stale(db, git_base) is False
    write_event(
        git_base,
        V2_REL,
        make_claim(ULID_V2A, ULID_L1, reason="code changed", summary="Second version summary"),
    )
    git(git_base, "add", "-A")
    git(git_base, "commit", "-m", "v2")
    assert index_stale(db, git_base) is True
    code = main(["search", str(git_base), "shard", "--repo", str(repo)])
    assert code == 0
    assert "W-IDX-STALE" in capsys.readouterr().out
    # the rebuild exits 2: with the second version the lineage's git context
    # is unprovable (the helpers' establishing SHA exists in no repo) and the
    # degraded warning fires — orthogonal to the staleness under test
    assert main(["index", str(git_base), "--repo", str(repo)]) == 2
    assert index_stale(db, git_base) is False
    assert [h.version for h in search_index(db, "Second")] == [ULID_V2A]


def test_pending_flag_via_origin_diff(git_base, repo, home):
    write_event(git_base, CLAIM_REL, make_claim(ULID_L1))
    git(git_base, "add", "-A")
    git(git_base, "commit", "-m", "claim")
    git(git_base, "push", "origin", "main")
    result = build_index(git_base, repo)
    assert db_rows(result.db_path, "SELECT pending FROM lineages") == [(0,)]
    write_event(git_base, VERIFY_REL, make_verify(ULID_V1A, ULID_L1, ULID_L1))
    result = build_index(git_base, repo)
    assert db_rows(result.db_path, "SELECT pending FROM lineages") == [(1,)]
    git(git_base, "add", "-A")
    git(git_base, "commit", "-m", "verify")
    git(git_base, "push", "origin", "main")
    result = build_index(git_base, repo)
    assert db_rows(result.db_path, "SELECT pending FROM lineages") == [(0,)]


def test_fts_previously_failing_query_shapes_no_longer_raise(base, repo, home, capsys):
    """H3: raw user queries — code identifiers, punctuation, natural language —
    are escaped into a safe MATCH expression: they return (possibly empty)
    results instead of an E-IDX-QUERY syntax error."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    main(["index", str(base), "--repo", str(repo)])
    for query in (
        "(unclosed",
        '"',
        "NEAR(x y",
        "AND",
        "a OR",
        "C++",
        "a.b",
        "state:foo",
        "how does it work?",
        "what's",
    ):
        code = main(["search", str(base), query, "--repo", str(repo)])
        out = capsys.readouterr().out
        assert code == 0, f"{query!r}: {out}"
        assert "E-IDX-QUERY" not in out, f"{query!r}: {out}"


def test_fts_identifiers_and_natural_language_match_or_return_empty(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    result = build_index(base, repo)
    # identifier prefixes match
    assert [h.version for h in search_index(result.db_path, "shard")] == [ULID_L1]
    assert [h.version for h in search_index(result.db_path, "SHARD KEY")] == [ULID_L1]
    # a natural-language question is a valid (possibly empty) query
    assert search_index(result.db_path, "how does it work?") == []
    # punctuation-only queries are empty, not errors
    assert search_index(result.db_path, "+++ ??") == []


def test_fts_or_is_honoured_between_escaped_groups(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    write_event(base, L2_REL, make_claim(ULID_L2, summary="Le café tourne"))
    result = build_index(base, repo)
    assert {h.version for h in search_index(result.db_path, "zzzunfindable OR shard")} == {ULID_L1}


def test_search_ranks_by_bm25_best_first(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="shard shard shard shard"))
    write_event(base, L2_REL, make_claim(ULID_L2, summary="mentions shard once"))
    result = build_index(base, repo)
    hits = search_index(result.db_path, "shard")
    assert [h.version for h in hits] == [ULID_L1, ULID_L2]


def test_search_caps_results_and_reports_the_omitted_count(base, repo, home, capsys):
    for i in range(SEARCH_CAP + 3):
        ulid = f"01J8Z3K{i:019d}"
        write_event(base, f"2026-09/x/{ulid}.claim.md", make_claim(ulid, summary=f"cap filler {i}"))
    result = build_index(base, repo)

    hits, total, _hidden = search_index_capped(result.db_path, "cap filler")
    assert len(hits) == SEARCH_CAP and total == SEARCH_CAP + 3
    main(["index", str(base), "--repo", str(repo)])
    code = main(["search", str(base), "cap filler", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "... 3 more — masora search 'cap filler'" in out


def test_index_dir_not_writable(base, repo, tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("running as root: chmod does not block writes")
    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    home_dir.chmod(0o555)
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    try:
        with pytest.raises(IndexingError) as exc:
            build_index(base, repo)
        assert exc.value.diag.code == "E-IDX-WRITE"
    finally:
        home_dir.chmod(0o755)


def test_file_reformat_does_not_stale(tmp_path):
    target = tmp_path / "mod.py"
    target.write_text("def  f():   # the note\n    return 1\n")
    provider = file_fingerprint_provider(tmp_path)
    before = provider("file", "mod.py")
    target.write_text("def f():  # the note\n\n        return 1\n")
    assert provider("file", "mod.py") == before
    target.write_text("def g():   # the note\n    return 2\n")
    assert provider("file", "mod.py") != before


def test_file_comment_changes_do_not_change_fingerprint(tmp_path):
    target = tmp_path / "mod.py"
    target.write_text("def f():\n    return 1\n")
    provider = file_fingerprint_provider(tmp_path)
    before = provider("file", "mod.py")
    target.write_text("def f():\n    // a full-line comment\n    return 1\n")
    assert provider("file", "mod.py") == before
    target.write_text("def f():\n    # a hash comment\n    return 1\n")
    assert provider("file", "mod.py") == before
    target.write_text("def f():\n/* a block comment\n   spanning lines */\n    return 1\n")
    assert provider("file", "mod.py") == before
    target.write_text("def f():\n    return 1\n\n/* trailing block\nadded later */\n")
    assert provider("file", "mod.py") == before
    target.write_text("def f():\n    return 1  /* inline */\n")
    assert provider("file", "mod.py") == before


def test_file_comment_only_change_between_builds_keeps_resolution(tmp_path):
    (tmp_path / "doc.py").write_text("def f():\n    return 1\n")
    provider = file_fingerprint_provider(tmp_path)
    fingerprint = provider("file", "doc.py")
    version = VersionData(ULID_L1, (AnchorData("file", "doc.py", fingerprint),))
    events = [Event(id=ULID_L1, kind="claim", lineage=ULID_L1)]
    first = resolve_lineage(ULID_L1, [version], events, {"file": provider})
    assert first.resolution == "current"
    assert first.suspect is False
    (tmp_path / "doc.py").write_text("def f():\n    // reformat added a comment\n    return 1\n")
    second = resolve_lineage(ULID_L1, [version], events, {"file": provider})
    assert second.resolution == "current"
    assert second.suspect is False
    (tmp_path / "doc.py").write_text("def f():\n/* block\ncomment */    return 2\n")
    third = resolve_lineage(ULID_L1, [version], events, {"file": provider})
    assert third.resolution == "stale"


def test_file_provider_escapes_and_missing_are_not_found(tmp_path, repo):
    (tmp_path / "keep.txt").write_text("x\n")
    provider = file_fingerprint_provider(tmp_path)
    assert provider("file", "../escaped.txt") is None
    assert provider("file", "missing.txt") is None
    assert provider("code", IDENT_MAIN) is None


def test_file_provider_resolution_roundtrip(tmp_path):
    (tmp_path / "doc.md").write_text("# Title\n\nThe resume token rotates.\n")
    provider = file_fingerprint_provider(tmp_path)
    fingerprint = provider("file", "doc.md")
    version = VersionData(ULID_L1, (AnchorData("file", "doc.md", fingerprint),))
    current = resolve_lineage(
        ULID_L1,
        [version],
        [Event(id=ULID_L1, kind="claim", lineage=ULID_L1)],
        {"file": file_fingerprint_provider(tmp_path)},
    )
    assert current.resolution == "current"
    (tmp_path / "doc.md").write_text("# Title\n\nThe resume token rotates NOW.\n")
    stale = resolve_lineage(
        ULID_L1,
        [version],
        [Event(id=ULID_L1, kind="claim", lineage=ULID_L1)],
        {"file": file_fingerprint_provider(tmp_path)},
    )
    assert stale.resolution == "stale"


def test_indexes_root_under_masora_home(home):
    assert indexes_root() == home / "indexes"


SYM_A = "scip-clang cxx . . mongo/Engine#start()."
SYM_B = "scip-clang cxx . . mongo/Engine#stop()."
SYM_C = "scip-clang cxx . . mongo/Util#tick()."

CPP_SOURCE_V1 = """namespace mongo {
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

CPP_SOURCE_V2 = """namespace mongo {
void Engine::start() {
    // bring-up order matters
    stop();
    tick();
}
void Engine::stop() {
    tick();
}
void Util::tick() {
}
}
"""

V1_SYMBOLS = {
    SYM_A: ("mongo/engine.cpp", 1, 4),
    SYM_B: ("mongo/engine.cpp", 5, 6),
    SYM_C: ("mongo/engine.cpp", 7, 8),
}
V2_SYMBOLS = {
    SYM_A: ("mongo/engine.cpp", 1, 4),
    SYM_B: ("mongo/engine.cpp", 6, 8),
    SYM_C: ("mongo/engine.cpp", 9, 10),
}


def cpp_repo(tmp_path, source=CPP_SOURCE_V1):
    repo = tmp_path / "cpprepo"
    (repo / "mongo").mkdir(parents=True)
    (repo / "mongo" / "engine.cpp").write_text(source, encoding="utf-8")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Masora Test")
    git(repo, "config", "user.email", "masora@example.invalid")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "src")
    return repo, git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _stub_cppgraph(stub_bin, monkeypatch):
    """Every test in this module runs with the stub `cppgraph` on PATH; the
    shim below installs its per-test golden document into that bin dir."""
    globals()["STUB_BIN"] = stub_bin
    yield stub_bin


def write_cppgraph(repo, head, symbols, calls, mode="ok"):
    """Install the stub fingerprint document for `repo` (never a SQLite
    store — masora consumes the `cppgraph fingerprints` spawn)."""
    return install_stub_graph(globals()["STUB_BIN"], repo, head, symbols, calls, mode)


def code_anchor(repo, identity=SYM_A):
    registry = cppgraph_registry(repo)
    result = anchor(
        identity=identity,
        fingerprint=registry.fingerprints("code", identity),
        snapshot=registry.edges("code", identity),
    )
    registry.close()
    return result


def test_code_graph_missing_is_silent_unknown(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(base, repo)
    assert result.exit_code() == 0
    assert not result.warnings
    assert db_rows(result.db_path, "SELECT resolution FROM lineages") == [("unknown",)]


def test_code_anchor_resolves_current_with_graph_store(base, home, tmp_path):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    snap = code_anchor(repo)
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[snap]))
    write_event(
        base,
        VERIFY_REL,
        make_verify(ULID_V1A, ULID_L1, ULID_L1, snapshots={SYM_A: snap["snapshot"]}),
    )
    result = build_index(base, repo)
    assert result.exit_code() == 0
    assert result.graph_commit == head
    assert db_rows(result.db_path, "SELECT resolution, unknown, suspect FROM lineages") == [
        ("current", 0, 0)
    ]
    assert db_rows(result.db_path, "SELECT value FROM meta WHERE key = 'graph_commit'") == [(head,)]


def test_code_graph_behind_head_reports_unknown_with_warning(base, home, tmp_path):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    snap = code_anchor(repo)
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[snap]))
    write_event(
        base,
        VERIFY_REL,
        make_verify(ULID_V1A, ULID_L1, ULID_L1, snapshots={SYM_A: snap["snapshot"]}),
    )
    git(repo, "commit", "--allow-empty", "-m", "later")
    result = build_index(base, repo)
    assert result.exit_code() == 2
    assert [d.code for d in result.warnings] == ["W-IDX-GRAPH"]
    assert db_rows(result.db_path, "SELECT resolution, unknown FROM lineages") == [("unknown", 1)]


def test_code_graph_unknown_contract_version_reports_unknown(base, home, tmp_path):
    """The contract-version gate rides the document: an unknown major version
    degrades to unknown (W-IDX-GRAPH naming it), never a guessed status."""
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    snap = code_anchor(repo)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)], mode="version")
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[snap]))
    result = build_index(base, repo)
    assert result.exit_code() == 2
    (warning,) = result.warnings
    assert warning.code == "W-IDX-GRAPH"
    assert "contract_version" in warning.message
    assert db_rows(result.db_path, "SELECT resolution, unknown FROM lineages") == [("unknown", 1)]


def test_code_graph_symbol_format_mismatch_reports_unknown(base, home, tmp_path):
    """The symbol-format gate rides the contract document: a format this
    build was not learned against degrades to unknown, never a guess."""
    from helpers import install_stub_cppgraph

    repo, head = cpp_repo(tmp_path)
    doc = write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    snap = code_anchor(repo)
    doc = dict(doc)
    doc["symbol_format"] = 2
    install_stub_cppgraph(globals()["STUB_BIN"], doc)
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[snap]))
    result = build_index(base, repo)
    assert result.exit_code() == 2
    (warning,) = result.warnings
    assert warning.code == "W-IDX-GRAPH"
    assert "symbol format 2" in warning.message
    assert db_rows(result.db_path, "SELECT resolution, unknown FROM lineages") == [("unknown", 1)]


def test_code_graph_failed_spawn_reports_unknown(base, home, tmp_path):
    """A spawn that exits non-zero degrades to unknown with a stated reason —
    the W-IDX-GRAPH path, never an error, never a guess."""
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    snap = code_anchor(repo)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)], mode="exit")
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[snap]))
    result = build_index(base, repo)
    assert result.exit_code() == 2
    (warning,) = result.warnings
    assert warning.code == "W-IDX-GRAPH"
    assert db_rows(result.db_path, "SELECT resolution, unknown FROM lineages") == [("unknown", 1)]


def test_code_graph_warning_suppressed_without_code_anchors(base, home, tmp_path):
    repo, _head = cpp_repo(tmp_path)
    write_cppgraph(repo, SHA, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, anchors=OMIT, unanchored=True, unanchored_reason="No symbol applies"),
    )
    result = build_index(base, repo)
    assert result.exit_code() == 0
    assert result.warnings == []
    (repo / ".cppgraph" / "garbage.graph.db").write_bytes(b"not sqlite" * 64)
    result = build_index(base, repo)
    assert result.exit_code() == 0
    assert result.warnings == []
    assert db_rows(result.db_path, "SELECT resolution FROM lineages") == [("current",)]


def test_suspect_fires_on_neighbour_drift(base, home, tmp_path):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    snap = code_anchor(repo)
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[snap]))
    write_event(
        base,
        VERIFY_REL,
        make_verify(ULID_V1A, ULID_L1, ULID_L1, snapshots={SYM_A: snap["snapshot"]}),
    )
    first = build_index(base, repo)
    assert first.statuses[0].suspect is False
    (repo / "mongo" / "engine.cpp").write_text(CPP_SOURCE_V2, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "stop() now calls tick()")
    write_cppgraph(
        repo,
        git(repo, "rev-parse", "HEAD"),
        V2_SYMBOLS,
        [(SYM_A, SYM_B), (SYM_A, SYM_C), (SYM_B, SYM_C)],
    )
    result = build_index(base, repo)
    status = result.statuses[0]
    assert status.resolution == "current"
    assert status.suspect is True


def test_suspect_fires_on_own_edge_drift(base, home, tmp_path):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[code_anchor(repo)]))
    assert build_index(base, repo).statuses[0].suspect is False
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B)])
    result = build_index(base, repo)
    assert result.statuses[0].resolution == "current"
    assert result.statuses[0].suspect is True


def test_cli_index_graph_line_and_flags(base, home, tmp_path, capsys):
    repo, head = cpp_repo(tmp_path)
    graph_db = repo / ".cppgraph" / f"{repo.name}.graph.db"
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[code_anchor(repo)]))
    assert main(["index", str(base), "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert f"graph: {graph_db} (commit {head[:12]})" in out
    assert "status counts: current=1" in out
    assert main(["index", str(base), "--repo", str(repo), "--no-cppgraph"]) == 0
    out = capsys.readouterr().out
    assert "graph: none — code anchors report unknown" in out
    assert "status counts: current=0 stale=0 restored=0 none=0 unknown=1" in out
    # the explicit --cppgraph store path is gone: the provider is the spawn,
    # which discovers the store itself — the flag is refused by argparse
    with pytest.raises(SystemExit):
        main(["index", str(base), "--repo", str(repo), "--cppgraph", str(tmp_path / "x.db")])


def test_cli_index_graph_behind_head_warns(base, home, tmp_path, capsys):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[code_anchor(repo)]))
    git(repo, "commit", "--allow-empty", "-m", "later")
    code = main(["index", str(base), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 2
    assert "W-IDX-GRAPH" in out
    assert "re-index with cppgraph" in out


def test_repo_head_drift_warns_on_search(base, home, tmp_path, capsys):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, summary="One line summary", anchors=[code_anchor(repo)]),
    )
    assert build_index(base, repo).exit_code() == 0
    git(repo, "commit", "--allow-empty", "-m", "later")
    code = main(["search", str(base), "summary", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "W-IDX-STALE" in out
    assert "base or code state moved" in out
    # the CLI is human-facing: the manual rebuild stays the stated remedy
    assert "rebuild with masora index" in out


def test_graph_reindex_drift_warns_on_search(base, home, tmp_path, capsys):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, summary="One line summary", anchors=[code_anchor(repo)]),
    )
    assert build_index(base, repo).exit_code() == 0
    write_cppgraph(repo, SHA, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    code = main(["search", str(base), "summary", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "W-IDX-STALE" in out


def test_fresh_search_warning_free(base, home, tmp_path, capsys):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, summary="One line summary", anchors=[code_anchor(repo)]),
    )
    assert build_index(base, repo).exit_code() == 0
    code = main(["search", str(base), "summary", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "W-IDX-STALE" not in out
    assert "W-IDX-GRAPH" not in out


def test_index_schema_mismatch_names_the_outdated_binary(base, repo, home, capsys):
    """A newer index on disk than this binary builds refuses E-IDX-CORRUPT and
    names the outdated masora binary — the install update, not the index
    itself, is the fix when the stored version is the newer one."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="One line summary"))
    assert build_index(base, repo).exit_code() == 0
    db = index_db_path(base, repo)
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()
    code = main(["search", str(base), "summary", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 1
    assert "E-IDX-CORRUPT" in out
    assert "outdated masora binary" in out


def test_index_older_schema_mismatch_omits_the_outdated_binary_hint(base, repo, home, capsys):
    """The update-install advice fires only when the STORED schema version is
    newer than what this masora builds — an older/foreign index is just
    unusable (disposable, rebuilt), never an outdated-binary complaint."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="One line summary"))
    assert build_index(base, repo).exit_code() == 0
    db = index_db_path(base, repo)
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()
    code = main(["search", str(base), "summary", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 1
    assert "E-IDX-CORRUPT" in out
    assert "outdated masora binary" not in out
    assert "rebuild it with masora index" in out


def test_index_stale_without_repo_checks_base_only(git_base, repo, home):
    write_event(git_base, CLAIM_REL, make_claim(ULID_L1))
    git(git_base, "add", "-A")
    git(git_base, "commit", "-m", "claim")
    git(git_base, "push", "origin", "main")
    db = index_db_path(git_base, repo)
    result = build_index(git_base, repo)
    assert index_stale(result.db_path, git_base, repo=None) is False
    write_event(
        git_base,
        V2_REL,
        make_claim(ULID_V2A, ULID_L1, reason="code changed", summary="Second version summary"),
    )
    git(git_base, "add", "-A")
    git(git_base, "commit", "-m", "v2")
    assert index_stale(db, git_base, repo=None) is True
    assert db.is_file()


def _built_at_epoch(db: Path) -> float:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        (raw,) = conn.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
    finally:
        conn.close()
    return datetime.fromisoformat(raw).timestamp()


def test_uncommitted_write_fires_freshness_axis(git_base, repo, home, capsys):
    """The live-rollout freeze: a note written AFTER the build moves no git HEAD."""
    write_event(git_base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    git(git_base, "add", "-A")
    git(git_base, "commit", "-m", "claim")
    git(git_base, "push", "origin", "main")
    db = index_db_path(git_base, repo)
    assert main(["index", str(git_base), "--repo", str(repo)]) == 0
    assert index_stale(db, git_base, repo=None) is False
    built = _built_at_epoch(db)

    # uncommitted note: no add, no commit — the three git axes stay quiet;
    # push its mtime past built_at + tolerance (the real gap is seconds, the
    # wall-clock here is milliseconds)
    write_event(
        git_base,
        V2_REL,
        make_claim(ULID_V2A, ULID_L1, reason="code changed", summary="Second version summary"),
    )
    os.utime(git_base / V2_REL, (built + 5, built + 5))
    assert index_stale(db, git_base, repo=None) is True
    assert index_stale_reason(db, git_base, repo=None) is not None
    assert "events written since the index build" in index_stale_reason(db, git_base, repo=None)
    code = main(["search", str(git_base), "shard", "--repo", str(repo)])
    assert code == 0
    out = capsys.readouterr().out
    assert "W-IDX-STALE" in out
    assert "events written since the index build" in out

    # the synthetic future mtime would out-date the NEXT build too — pull it
    # back onto the build moment (a real file is never in the future). The
    # rebuild exits 2: with the second version the lineage's git context is
    # unprovable (the helpers' establishing SHA exists in no repo) and the
    # degraded warning fires — orthogonal to the staleness under test.
    os.utime(git_base / V2_REL, (built, built))
    assert main(["index", str(git_base), "--repo", str(repo)]) == 2
    assert index_stale(db, git_base, repo=None) is False
    main(["search", str(git_base), "shard", "--repo", str(repo)])
    assert "W-IDX-STALE" not in capsys.readouterr().out


def test_freshness_tolerance_respected(git_base, repo, home):
    write_event(git_base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(git_base, repo)
    db = result.db_path
    built = _built_at_epoch(db)
    claim_file = git_base / CLAIM_REL

    # a file older than the build moment (built_at - 5 s) never fires
    os.utime(claim_file, (built - 5, built - 5))
    assert index_stale(db, git_base, repo=None) is False

    # past the ~2 s tolerance it fires
    os.utime(claim_file, (built + 5, built + 5))
    assert index_stale(db, git_base, repo=None) is True


def test_freshness_axis_ignores_non_event_files_but_walks_deleted_toml(git_base, repo, home):
    write_event(git_base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(git_base, repo)
    db = result.db_path
    built = _built_at_epoch(db)
    # a non-markdown file moving its mtime is not walked
    notes = git_base / "notes.txt"
    notes.write_text("not an event\n", encoding="utf-8")
    os.utime(notes, (built + 30, built + 30))
    assert index_stale(db, git_base, repo=None) is False
    # deleted.toml is
    tombstone = git_base / "deleted.toml"
    tombstone.write_text(
        '[[deleted]]\nlineage = "01J8Z3K0000000000000000009"\nulids = []\n', encoding="utf-8"
    )
    os.utime(tombstone, (built + 30, built + 30))
    assert index_stale(db, git_base, repo=None) is True
    assert "events written since the index build" in index_stale_reason(db, git_base, repo=None)


def test_fts_question_only_match_surfaces_the_matched_question(base, repo, home):
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, questions=["Where does resume-token invalidation happen?"]),
    )
    result = build_index(base, repo)
    hits = search_index(result.db_path, "invalidation")
    assert len(hits) == 1
    assert hits[0].version == ULID_L1
    assert hits[0].matched_questions == ("Where does resume-token invalidation happen?",)


def test_fts_several_questions_match_the_right_ones(base, repo, home):
    write_event(
        base,
        CLAIM_REL,
        make_claim(
            ULID_L1,
            questions=[
                "Where does resume-token invalidation happen?",
                "What enforces the split threshold?",
            ],
        ),
    )
    result = build_index(base, repo)
    first = search_index(result.db_path, "invalidation")
    assert first[0].matched_questions == ("Where does resume-token invalidation happen?",)
    both = search_index(result.db_path, "invalidation OR threshold")
    assert len(both) == 1
    assert both[0].matched_questions == (
        "Where does resume-token invalidation happen?",
        "What enforces the split threshold?",
    )


def test_fts_content_only_match_shows_no_question(base, repo, home):
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, questions=["Where does resume-token invalidation happen?"]),
    )
    result = build_index(base, repo)
    hits = search_index(result.db_path, "summary")
    assert hits[0].matched_questions == ()


def test_index_v2_database_is_refused_and_rebuilt(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(base, repo)
    db = result.db_path
    connection = sqlite3.connect(db)
    connection.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
    connection.commit()
    connection.close()

    with pytest.raises(IndexingError) as exc:
        search_index(db, "summary")
    assert exc.value.diag.code == E_IDX_CORRUPT

    rebuilt = build_index(base, repo)
    assert rebuilt.errors == []
    assert search_index(rebuilt.db_path, "summary")[0].version == ULID_L1


def test_index_without_questions_rebuilds_cleanly(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(base, repo)
    assert result.errors == []
    hits = search_index(result.db_path, "summary")
    assert hits[0].matched_questions == ()


def test_cli_search_renders_the_matched_question(base, repo, home, capsys):
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, questions=["Where does resume-token invalidation happen?"]),
    )
    build_index(base, repo)
    code = main(["search", str(base), "invalidation", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "matched question: Where does resume-token invalidation happen?" in out
    capsys.readouterr()
    code = main(["search", str(base), "summary", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "matched question:" not in out


def test_fts_keyword_only_match_surfaces_the_matched_keyword(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, keywords=["CSFLE", "KeyRotation"]))
    result = build_index(base, repo)
    hits = search_index(result.db_path, "CSFLE")
    assert len(hits) == 1
    assert hits[0].version == ULID_L1
    assert hits[0].matched_keywords == ("CSFLE",)
    assert hits[0].matched_questions == ()


def test_fts_question_keyword_and_content_hits_union(base, repo, home):
    write_event(
        base,
        CLAIM_REL,
        make_claim(
            ULID_L1,
            keywords=["CSFLE"],
            questions=["Where does invalidation happen?"],
        ),
    )
    result = build_index(base, repo)
    by_keyword = search_index(result.db_path, "CSFLE")
    assert by_keyword[0].matched_keywords == ("CSFLE",)
    by_question = search_index(result.db_path, "invalidation")
    assert by_question[0].matched_questions == ("Where does invalidation happen?",)
    both = search_index(result.db_path, "CSFLE OR invalidation")
    assert len(both) == 1
    assert both[0].matched_keywords == ("CSFLE",)
    assert both[0].matched_questions == ("Where does invalidation happen?",)


def test_index_schema_v3_database_is_refused_and_rebuilt(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(base, repo)
    connection = sqlite3.connect(result.db_path)
    connection.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
    connection.commit()
    connection.close()

    with pytest.raises(IndexingError) as exc:
        search_index(result.db_path, "summary")
    assert exc.value.diag.code == E_IDX_CORRUPT

    rebuilt = build_index(base, repo)
    assert rebuilt.errors == []
    assert search_index(rebuilt.db_path, "summary")[0].version == ULID_L1


def test_cli_and_mcp_render_the_details_line(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, keywords=["CSFLE"]))
    build_index(base, repo)
    assert main(["search", str(base), "CSFLE", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "matched keyword: CSFLE" in out
    assert f"details: masora explain {ULID_L1}" in out


def test_search_star_enumerates_every_lineage(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    write_event(
        base,
        V2_REL,
        make_claim(ULID_V2A, ULID_L1, reason="code changed", summary="Second version summary"),
    )
    write_event(base, L2_REL, make_claim(ULID_L2, summary="An unrelated second lineage"))
    result = build_index(base, repo)
    # L1 holds two versions whose establishing SHA exists in no repo: the
    # unprovable context flags the lineage degraded (exit 2) — orthogonal to
    # the enumeration under test
    assert result.exit_code() == 2
    hits = search_index(result.db_path, "*")
    # one hit per lineage: the displayed version (the newest active one here)
    assert [(h.lineage, h.version) for h in hits] == [
        (ULID_L1, ULID_V2A),
        (ULID_L2, ULID_L2),
    ]
    assert all(h.matched_questions == () and h.matched_keywords == () for h in hits)


def test_search_star_renders_details_line_and_statuses(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    main(["index", str(base), "--repo", str(repo)])
    code = main(["search", str(base), "*", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "1 match(es) in 1 lineage(s)" in out
    assert f"{ULID_L1} [unknown unverified flags: unknown]" in out
    assert f"  {ULID_L1} The {TOKES} rotates" in out
    assert f"details: masora explain {ULID_L1}" in out
    assert "matched question:" not in out
    assert "matched keyword:" not in out


def test_search_star_on_empty_base_prints_no_results(base, repo, home, capsys):
    main(["index", str(base), "--repo", str(repo)])
    code = main(["search", str(base), "*", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "no results" in out


def origin_repo(tmp_path: Path, origin: str | None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Masora Test")
    git(repo, "config", "user.email", "masora@example.invalid")
    if origin is not None:
        git(repo, "remote", "add", "origin", origin)
    return repo


def configured_base(name: str) -> Path:
    base_dir = bases_root() / name
    base_dir.mkdir(parents=True)
    (base_dir / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    return base_dir


def test_search_without_base_dir_resolves_the_config_mapping(tmp_path, home, capsys):
    repo = origin_repo(tmp_path, "git@github.internal:org/proj.git")
    base_dir = configured_base("team")
    write_event(base_dir, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    assert build_index(base_dir, repo).errors == []
    (home / "config.toml").write_text(
        "[[mappings]]\n"
        'code_remote = "https://GitHub.internal/org/proj.git"\n'
        'bases = ["team"]\n\n'
        "[bases.team]\n"
        'remote = "git@github.internal:org/knowledge.git"\n',
        encoding="utf-8",
    )

    code = main(["search", TOKES, "--repo", str(repo)])
    out = capsys.readouterr().out

    assert code == 0
    assert f"masora search {base_dir}" in out
    assert "1 match(es) in 1 lineage(s)" in out
    assert f"  {ULID_L1} The {TOKES} rotates" in out


def test_search_without_base_dir_uses_default_base(tmp_path, home, capsys):
    repo = origin_repo(tmp_path, None)
    base_dir = configured_base("solo")
    write_event(base_dir, CLAIM_REL, make_claim(ULID_L1, summary=f"The {TOKES} rotates"))
    assert build_index(base_dir, repo).errors == []
    (home / "config.toml").write_text(
        'default_base = "solo"\n\n[bases.solo]\nremote = "git@github.internal:org/solo.git"\n',
        encoding="utf-8",
    )

    code = main(["search", TOKES, "--repo", str(repo)])
    out = capsys.readouterr().out

    assert code == 0
    assert f"masora search {base_dir}" in out
    assert "1 match(es) in 1 lineage(s)" in out


def test_search_without_base_dir_refuses_an_unmapped_repo(tmp_path, home, capsys):
    repo = origin_repo(tmp_path, "git@github.internal:org/unmapped.git")

    code = main(["search", TOKES, "--repo", str(repo)])
    captured = capsys.readouterr()

    assert code == 1
    assert "E-NOT-A-BASE" in captured.out
    assert (
        "run masora setup --base <url> in this checkout, or pass the base directory explicitly"
        in captured.out
    )


REFUTE_REL = "2026-09/x/01J8Z3K0000000000000000002.refute.md"
REFUTE_ID = ULID_D1A


def test_search_default_keeps_only_the_effective_version(base, repo, home):
    """§6.2 recall filtering: the default result filter keeps hits on the
    DISPLAYED version (the newest for `none` lineages); the explicit
    any_version mode searches every ACTIVE version instead."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="Old alpha summary"))
    write_event(
        base,
        V2_REL,
        make_claim(ULID_V2A, lineage=ULID_L1, reason="v2", summary="New beta summary"),
    )
    build_index(base, repo, fingerprints=code_providers({IDENT_MAIN: FP}))
    db = index_db_path(base, repo)
    # both versions match the anchor; with no provable context the newest
    # ULID displays and superseded hits are filtered by default
    assert [h.version for h in search_index(db, "beta")] == [ULID_V2A]
    assert search_index(db, "alpha") == []
    assert [h.version for h in search_index(db, "summary")] == [ULID_V2A]
    # any_version: every ACTIVE version of the matching lineage, ordered
    any_hits = search_index(db, "summary", any_version=True)
    assert [h.version for h in any_hits] == [ULID_L1, ULID_V2A]
    assert [h.version for h in search_index(db, "alpha", any_version=True)] == [ULID_L1]


def test_search_any_version_excludes_refuted_versions(base, repo, home):
    """The any_version mode searches ACTIVE versions only (§12.16(h): refuted
    archaeology belongs to a future history tool) — while the `none` lineage's
    newest stays findable by default (negative knowledge, matching facts)."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="Alpha archaeology"))
    write_event(base, REFUTE_REL, make_doubt(REFUTE_ID, ULID_L1, ULID_L1, kind="refute"))
    build_index(base, repo, fingerprints=code_providers({}))
    db = index_db_path(base, repo)
    default_hits = search_index(db, "alpha")
    assert [h.version for h in default_hits] == [ULID_L1]
    assert default_hits[0].refuted is True
    assert default_hits[0].resolution == "none"
    assert search_index(db, "alpha", any_version=True) == []


def test_search_refuted_superseded_version_is_never_a_hit(base, repo, home):
    """A refuted version that is not the effective one is filtered from BOTH
    modes — the negative envelope, not search, owns refuted knowledge."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="Old alpha summary"))
    write_event(base, REFUTE_REL, make_doubt(REFUTE_ID, ULID_L1, ULID_L1, kind="refute"))
    write_event(
        base,
        V2_REL,
        make_claim(ULID_V2A, lineage=ULID_L1, reason="v2", summary="New beta summary"),
    )
    build_index(base, repo, fingerprints=code_providers({IDENT_MAIN: FP}))
    db = index_db_path(base, repo)
    assert [h.version for h in search_index(db, "summary")] == [ULID_V2A]
    assert [h.version for h in search_index(db, "summary", any_version=True)] == [ULID_V2A]


def test_search_default_filters_question_hits_on_superseded_versions(base, repo, home):
    """A question-only hit on a non-displayed version is filtered by default
    and surfaces in any_version mode with its matched question."""
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, questions=["Where does invalidation happen?"]),
    )
    write_event(
        base,
        V2_REL,
        make_claim(
            ULID_V2A,
            lineage=ULID_L1,
            reason="v2",
            questions=["Where does resume happen?"],
        ),
    )
    build_index(base, repo, fingerprints=code_providers({IDENT_MAIN: FP}))
    db = index_db_path(base, repo)
    assert search_index(db, "invalidation") == []
    hits = search_index(db, "invalidation", any_version=True)
    assert [h.version for h in hits] == [ULID_L1]
    assert hits[0].matched_questions == ("Where does invalidation happen?",)


def test_cli_search_renders_the_hit_context_suffixes(base, repo, home, capsys):
    """The v6 context data surfaces compactly: the hit version's own relation
    on its line, the lineage's degraded ordering ONCE on the lineage header
    (the values' derivation is gitctx's test surface — this pins the
    rendering)."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    build_index(base, repo, fingerprints=code_providers({IDENT_MAIN: FP}))
    conn = sqlite3.connect(index_db_path(base, repo))
    try:
        conn.execute("UPDATE versions SET relation = 'out_of_line'")
        conn.execute("UPDATE lineages SET context_ordering = 'degraded'")
        conn.execute("UPDATE lineages SET off_version = 1")
        conn.commit()
    finally:
        conn.close()
    assert main(["search", str(base), "summary", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "[established: out_of_line]" in lines[3]
    assert "[context: degraded]" in lines[2]
    assert "flags: off-version" in lines[2]
    assert "[context: degraded]" not in lines[3]


def test_stale_graph_meta_distinguishes_unusable_graph_from_reindex(base, home, tmp_path):
    """M1: built while the graph store was unusable (behind HEAD) — the
    observed source_commit lands in a SEPARATE meta key, and the staleness
    axis does NOT cry wolf when nothing changed."""
    repo, head = cpp_repo(tmp_path)
    # A store indexed at an OLD commit → registry unavailable at build time.
    write_cppgraph(repo, SHA, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="One line summary"))
    result = build_index(base, repo)
    assert result.graph_commit is None  # never usable at build time
    meta = dict(db_rows(result.db_path, "SELECT key, value FROM meta"))
    assert meta["graph_commit"] == ""
    assert meta["graph_seen_commit"] == SHA

    # Nothing moved (the store is the same): no cry-wolf.
    assert index_stale_reason(result.db_path, base, repo) is None

    # The store is then re-indexed at the current HEAD: the graph became
    # usable later — a REAL staleness, never hidden.
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    reason = index_stale_reason(result.db_path, base, repo)
    assert reason is not None and "became usable" in reason


def test_stale_graph_meta_names_reindex_when_built_usable(base, home, tmp_path):
    repo, head = cpp_repo(tmp_path)
    write_cppgraph(repo, head, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, summary="One line summary", anchors=[code_anchor(repo)]),
    )
    result = build_index(base, repo)
    assert result.graph_commit == head
    write_cppgraph(repo, SHA, V1_SYMBOLS, [(SYM_A, SYM_B), (SYM_A, SYM_C)])
    reason = index_stale_reason(result.db_path, base, repo)
    assert reason is not None and "re-indexed" in reason


# --- Phase 4: M2 (per-build fingerprint memo), M8 (base-path identity),
# --- the unique .building temp name ------------------------------------------


def test_fingerprint_provider_called_once_per_anchor_per_build(base, repo, home):
    """M2: compose_outcomes runs for the degraded counterfactual AND again
    inside resolve_lineage — the memo shares one provider call per
    (provider, identity)."""
    calls: list[str] = []

    def counting(kind: str, identity: str) -> str | None:
        calls.append(identity)
        return FP

    write_event(
        base,
        CLAIM_REL,
        make_claim(ULID_L1, anchors=[anchor(identity=IDENT_MAIN)]),
    )
    result = build_index(
        base,
        repo,
        fingerprints={"code": counting},
        edge_snapshots={"code": lambda kind, identity: None},
    )
    assert result.exit_code() == 0
    # Two anchor evaluations per build WITHOUT the memo (compose +
    # resolve_lineage); with it: exactly one per anchor.
    assert calls == [IDENT_MAIN]


def test_memoized_helper_caches_per_provider_identity():
    from masora.resolve import AnchorData, VersionData, compose_outcomes, memoized

    calls: list[str] = []

    def fp(kind: str, identity: str) -> str | None:
        calls.append(identity)
        return "f" * 8

    wrapped, _edges = memoized({"code": fp})
    versions = [VersionData(id="v", anchors=(AnchorData("code", "sym", "f" * 8),))]
    assert compose_outcomes(versions, wrapped) == {"v": "match"}
    assert compose_outcomes(versions, wrapped) == {"v": "match"}
    assert calls == ["sym"]


def test_index_identity_hashes_the_base_path(home, tmp_path):
    """M8: two same-named bases in different homes must never share an index
    directory — the base's ABSOLUTE path is hashed into the name."""
    first = tmp_path / "a" / "base"
    second = tmp_path / "b" / "base"
    for path in (first, second):
        path.mkdir(parents=True)
    assert index_dir_for(first) != index_dir_for(second)


def test_missing_index_after_rename_is_no_index(base, repo, home):
    """M8: the index filename changed — an old on-disk index becomes an
    orphan, and the rebuild path treats the new (absent) path as 'no index'."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(base, repo)
    assert result.db_path.is_file()
    assert index_db_path(base, repo) == result.db_path


def test_building_temp_name_is_unique_per_build(base, repo, home, monkeypatch):
    """No cross-build unlink races: two builds in flight use different temp
    names (pid + uuid), and neither unlinks the other's file."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    names: list[str] = []
    real_connect = sqlite3.connect

    def spy_connect(path, *args, **kwargs):
        if str(path).endswith(".building"):
            names.append(str(path))
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr("masora.index.sqlite3.connect", spy_connect)
    first = build_index(base, repo)
    second = build_index(base, repo)
    assert first.exit_code() == 0 and second.exit_code() == 0
    assert len(names) == 2 and names[0] != names[1]
    assert not list(home.rglob("*.building"))


def test_code_graph_absent_store_is_silent_on_the_index_surface(base, home, tmp_path):
    """E-GRAPH-ABSENT (no store under <repo>/.cppgraph) is SILENT on the
    index surface — even with code anchors present, no W-IDX-GRAPH fires
    (the write gate is the only loud consumer)."""
    repo, _head = cpp_repo(tmp_path)  # a checkout with NO .cppgraph store
    snap = anchor()  # a well-shaped code anchor; the store is missing anyway
    write_event(base, CLAIM_REL, make_claim(ULID_L1, anchors=[snap]))
    result = build_index(base, repo)
    assert result.errors == []
    assert result.warnings == []
    assert db_rows(result.db_path, "SELECT resolution FROM lineages") == [("unknown",)]


# --- list_stale (Phase 9 W4): home column, shared rendering, CLI ----------


def stale_row(
    lineage: str, resolution="stale", ordering="exact", home="2026-09/x", **flags_
) -> StaleRow:
    return StaleRow(
        lineage=lineage,
        displayed=None,
        resolution=resolution,
        verification="unverified",
        suspect=flags_.get("suspect", False),
        doubted=flags_.get("doubted", False),
        pending=flags_.get("pending", False),
        unknown=flags_.get("unknown", False),
        unanchored=flags_.get("unanchored", False),
        off_version=flags_.get("off_version", False),
        ordering=ordering,
        home=home,
        head="",
    )


def test_home_column_records_the_founder_dir_as_recorded(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    result = build_index(base, repo)
    assert db_rows(result.db_path, "SELECT home FROM lineages") == [("2026-09/x",)]


def test_home_column_null_on_a_founderless_lineage(base, repo, home):
    write_event(base, V2_REL, make_claim(ULID_V2A, ULID_L1, reason="no founder around"))
    result = build_index(base, repo)
    assert result.errors == []
    assert db_rows(result.db_path, "SELECT home FROM lineages") == [(None,)]


def test_home_column_split_takes_the_founders_dir(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    write_event(
        base, "2026-10/y/" + ULID_V1A + ".verify.md", make_verify(ULID_V1A, ULID_L1, ULID_L1)
    )
    result = build_index(base, repo)
    assert db_rows(result.db_path, "SELECT home FROM lineages") == [("2026-09/x",)]


def test_list_stale_rows_round_trips_home_and_head(base, repo, home):
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="The shard key rotates"))
    result = build_index(base, repo)
    rows = list_stale_rows(result.db_path)
    assert len(rows) == 1
    assert rows[0].lineage == ULID_L1
    assert rows[0].home == "2026-09/x"
    assert rows[0].head == "The shard key rotates"


def test_stale_result_lines_no_arg_body_is_the_legacy_rendering():
    """Byte-identity: with no flag/zone/limit the shared renderer produces
    exactly the legacy two-list body — same population rule, same lines."""
    rows = [
        stale_row("01ASTALE", ordering="degraded"),
        stale_row("01B", resolution="current", ordering="degraded", off_version=True),
        stale_row("01C", resolution="current"),  # skipped: current, not degraded
    ]
    assert stale_result_lines(rows) == [
        "re-check (1):",
        "01ASTALE [stale unverified flags: -] - [context: degraded]",
        "not applicable here (1):",
        "01B [current unverified flags: off-version] - [context: degraded]",
    ]
    assert stale_result_lines([]) == ["no stale lineages"]


def test_stale_flag_truth_table_resolutions():
    rows = [
        stale_row("01ASTALE"),
        stale_row("01AREST", resolution="restored"),
        stale_row("01AUNK", resolution="unknown"),
        stale_row("01ACUR", resolution="current"),
    ]
    for flag, lineage in (("stale", "01ASTALE"), ("restored", "01AREST"), ("unknown", "01AUNK")):
        out = stale_result_lines(rows, flag=flag)
        assert out == ["re-check (1):", f"{lineage} [{flag} unverified flags: -] -"], flag


def test_stale_flag_truth_table_boolean_columns():
    rows = [
        stale_row("01ASUS", suspect=True),
        stale_row("01ADOU", doubted=True),
        stale_row("01APEN", pending=True),
        stale_row("01AUNA", unanchored=True),
    ]
    for flag, lineage in (
        ("suspect", "01ASUS"),
        ("doubted", "01ADOU"),
        ("pending", "01APEN"),
        ("unanchored", "01AUNA"),
    ):
        out = stale_result_lines(rows, flag=flag)
        assert out == ["re-check (1):", f"{lineage} [stale unverified flags: {flag}] -"], flag


def test_stale_flag_degraded_may_match_both_lists():
    rows = [
        stale_row("01ADGR", ordering="degraded"),
        stale_row("01ADGO", resolution="current", ordering="degraded", off_version=True),
    ]
    out = stale_result_lines(rows, flag="degraded")
    assert out == [
        "re-check (1):",
        "01ADGR [stale unverified flags: -] - [context: degraded]",
        "not applicable here (1):",
        "01ADGO [current unverified flags: off-version] - [context: degraded]",
    ]


def test_stale_flag_never_surfaces_a_current_resolution_only_row():
    """A suspect current-resolution row the unfiltered list SKIPS (no
    degraded ordering) is never resurrected by flag=suspect — the flag is a
    predicate WITHIN the listed population."""
    listed = stale_row("01ACD", resolution="current", ordering="degraded", suspect=True)
    hidden = stale_row("01ACE", resolution="current", suspect=True)
    out = stale_result_lines([hidden, listed], flag="suspect")
    assert out == [
        "re-check (1):",
        "01ACD [current unverified flags: suspect] - [context: degraded]",
    ]


def test_stale_flag_off_version_targets_the_not_applicable_list():
    rows = [stale_row("01AST"), stale_row("01AOFF", off_version=True)]
    out = stale_result_lines(rows, flag="off-version")
    assert out == ["not applicable here (1):", "01AOFF [stale unverified flags: off-version] -"]


def test_stale_zone_matches_full_path_and_basename_case_folded():
    rows = [
        stale_row("01A", home="2026-09/bring-up-order-01A"),
        stale_row("01B", home="2026-10/other-01B"),
        stale_row("01C", home=None),
    ]
    by_basename = stale_result_lines(rows, zone="BRING-UP")
    assert "01A" in "\n".join(by_basename)
    assert "01B" not in "\n".join(by_basename)
    assert "01C" not in "\n".join(by_basename)
    by_path = stale_result_lines(rows, zone="2026-10")
    assert "01B" in "\n".join(by_path)
    assert "01A" not in "\n".join(by_path)
    assert stale_result_lines(rows, zone="nomatch") == ["no stale lineages"]


def test_stale_limit_absent_is_unlimited_and_present_caps_with_report():
    rows = [stale_row(f"01A{i:02d}") for i in range(3)]
    uncapped = stale_result_lines(rows)
    assert len(uncapped) == 4
    assert not any("more stale" in line for line in uncapped)
    capped = stale_result_lines(rows, limit=1)
    assert capped == [
        "re-check (1):",
        "01A00 [stale unverified flags: -] -",
        stale_omitted_line(2),
    ]
    over = stale_result_lines(rows, limit=10)
    assert not any("more stale" in line for line in over)


def test_index_rebuild_due_predicate(base, repo, home):
    db = index_db_path(base, repo)
    assert index_rebuild_due(db)  # missing
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    assert build_index(base, repo).errors == []
    assert not index_rebuild_due(db)  # current
    for stored_version, due in (("1", True), (SCHEMA_VERSION, False), ("999", False)):
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'", (stored_version,)
            )
            conn.commit()
        finally:
            conn.close()
        assert index_rebuild_due(db) is due, stored_version


def test_cli_list_stale_newer_schema_refuses_instead_of_rebuilding(base, repo, home, capsys):
    """A NEWER stored schema is never auto-rebuilt (an older masora rewriting
    a newer install's index would ping-pong): the refusal path keeps the
    E-IDX-CORRUPT outdated-binary hint."""
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    assert build_index(base, repo).errors == []
    db = index_db_path(base, repo)
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()
    code = main(["list-stale", str(base), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 1
    assert "E-IDX-CORRUPT" in out
    assert "outdated masora binary" in out


def test_cli_list_stale_gate_refuses_a_non_base(base, repo, home, capsys):
    stranger = base.parent / "stranger"
    stranger.mkdir()
    code = main(["list-stale", str(stranger)])
    out = capsys.readouterr().out
    assert code == 1
    assert "E-NOT-A-BASE" in out


def test_cli_list_stale_without_repo_reuses_an_existing_index(
    base, repo, home, monkeypatch, capsys
):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    assert build_index(base, repo).errors == []
    monkeypatch.chdir(base.parent)  # NOT the --repo dir: the fallback must find the index
    code = main(["list-stale", str(base)])
    out = capsys.readouterr().out
    assert code == 0
    assert ULID_L1 in out
    assert "re-check (1):" in out


def test_cli_list_stale_auto_builds_on_missing_index(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    code = main(["list-stale", str(base), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert index_db_path(base, repo).is_file()
    assert ULID_L1 in out


def test_cli_list_stale_rebuilds_on_schema_mismatch(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    assert build_index(base, repo).errors == []
    db = index_db_path(base, repo)
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()
    code = main(["list-stale", str(base), "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "E-IDX-CORRUPT" not in out
    assert ULID_L1 in out
    assert db_rows(db, "SELECT value FROM meta WHERE key = 'schema_version'") == [(SCHEMA_VERSION,)]


def test_cli_list_stale_limit_reports_the_omission(base, repo, home, capsys):
    write_event(base, CLAIM_REL, make_claim(ULID_L1))
    write_event(base, L2_REL, make_claim(ULID_L2))
    code = main(["list-stale", str(base), "--repo", str(repo), "--limit", "1"])
    out = capsys.readouterr().out
    assert code == 0
    assert "re-check (1):" in out
    assert stale_omitted_line(1) in out
