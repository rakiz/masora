"""Layer-2 amendment tests (docs/FORMAT_AMENDMENT_LAYER2.md): the marking's
all-or-nothing validation, the structural rejection, layer-2 lineages folding
exactly like layer 1, the index v8 keyed filter and the facts layer-1-only
injection rule."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from helpers import (
    SHA,
    ULID_L1,
    ULID_L2,
    make_claim,
    make_doubt,
    make_verify,
    write_event,
)

from masora.checker import check_base
from masora.cli import main
from masora.diagnostics import (
    E_CANON_QUOTE,
    E_KEYED_LAYER,
    E_LAYER2_SCHEMA,
    E_LAYER2_STRUCTURAL,
    E_VERSION,
    W_LAYER2_UNANCHORED,
    CheckFailure,
)
from masora.frontmatter import load_frontmatter
from masora.index import (
    SCHEMA_VERSION,
    build_index,
    search_index_capped,
    search_layer2_capped,
)
from masora.schema import LAYER2_FORMAT_VERSION, validate_event

BLOCK = {
    "origin": "redwood-bf-triage",
    "entry_kind": "mechanism",
    "task_id": "BF-1234",
    "revision": "v8.0.3-rc2",
    "error_class": "CSFLE-range",
}

CLAIM_REL = f"2026-09/x/{ULID_L1}.claim.md"
L2_REL = f"2026-09/x/{ULID_L2}.claim.md"
VERIFY_REL = "2026-09/x/01J8Z3K0000000000000000009.verify.md"


def layer2_claim(uid: str, **overrides) -> dict:
    kwargs = {
        "format_version": LAYER2_FORMAT_VERSION,
        "layer": 2,
        "summary": "Resume token leaks on shard key change",
        "statement": "Mechanism: … Remedy: …",
        **BLOCK,
        **overrides,
    }
    return make_claim(
        uid,
        anchors=[],
        unanchored=True,
        unanchored_reason="no symbol resolver yet",
        recorded_at={"commit": SHA, "graph_commit": None},
        **kwargs,
    )


def validate(data: dict, kind: str):
    return validate_event(data, kind, "test.md")


def expect_error(data: dict, kind: str, code: str) -> None:
    with pytest.raises(CheckFailure) as exc:
        validate(data, kind)
    assert exc.value.diag.code == code, exc.value.diag.message


# --- Schema validation table ---------------------------------------------


def test_valid_layer2_unanchored_claim():
    record = validate(layer2_claim(ULID_L1), "claim")
    assert record.layer == 2
    assert record.origin == "redwood-bf-triage"
    assert record.entry_kind == "mechanism"
    assert record.task_id == "BF-1234"
    assert record.revision == "v8.0.3-rc2"
    assert record.error_class == "CSFLE-range"
    assert record.reprocase is None


def test_valid_layer2_anchored_claim():
    data = make_claim(ULID_L1, format_version=LAYER2_FORMAT_VERSION, layer=2, **BLOCK)
    record = validate(data, "claim")
    assert record.layer == 2


def test_valid_layer2_with_reprocase():
    data = layer2_claim(ULID_L1, reprocase="rc-77")
    assert validate(data, "claim").reprocase == "rc-77"


def test_explicit_layer1_stays_valid():
    data = make_claim(ULID_L1, layer=1)
    assert validate(data, "claim").layer == 1


@pytest.mark.parametrize("field", [*BLOCK, "reprocase"])
def test_block_field_without_layer_rejected(field):
    data = make_claim(ULID_L1, **{field: BLOCK.get(field, "rc-77")})
    expect_error(data, "claim", E_LAYER2_SCHEMA)


def test_layer2_without_full_block_rejected():
    for field in BLOCK:
        data = layer2_claim(ULID_L1)
        data.pop(field)
        expect_error(data, "claim", E_LAYER2_SCHEMA)


def test_layer2_null_block_field_rejected():
    data = layer2_claim(ULID_L1, task_id=None)
    expect_error(data, "claim", E_LAYER2_SCHEMA)


@pytest.mark.parametrize("bad", [3, 0, "2", 1.0, True])
def test_layer_out_of_enum_rejected(bad):
    data = layer2_claim(ULID_L1, layer=bad)
    expect_error(data, "claim", E_LAYER2_SCHEMA)


def test_entry_kind_enum_rejected():
    data = layer2_claim(ULID_L1, entry_kind="hypothesis")
    expect_error(data, "claim", E_LAYER2_SCHEMA)


@pytest.mark.parametrize(
    "field, value",
    [("task_id", ""), ("revision", "two\nlines"), ("origin", 42), ("error_class", [])],
)
def test_block_field_shape_rejected(field, value):
    data = layer2_claim(ULID_L1, **{field: value})
    expect_error(data, "claim", E_LAYER2_SCHEMA)


def test_layer2_structural_rejected():
    data = make_claim(
        ULID_L1, format_version=LAYER2_FORMAT_VERSION, layer=2, **BLOCK, **{"class": "structural"}
    )
    expect_error(data, "claim", E_LAYER2_STRUCTURAL)


@pytest.mark.parametrize("kind", ["verify", "doubt", "refute", "same-as"])
def test_layer2_fields_forbidden_on_other_kinds(kind):
    if kind == "verify":
        event = make_verify("01J8Z3K0000000000000000009", ULID_L1, ULID_L1)
    elif kind == "same-as":
        event = {
            "format_version": 1,
            "id": "01J8Z3K0000000000000000009",
            "lineage": ULID_L1,
            "kind": "same-as",
            "targets": ULID_L1,
            "canonical": ULID_L2,
            "source": "human",
            "recorded_at": {"commit": SHA, "graph_commit": None},
            "reason": "why",
        }
    else:
        event = {
            "format_version": 1,
            "id": "01J8Z3K0000000000000000009",
            "lineage": ULID_L1,
            "kind": kind,
            "targets": "01J8Z3K0000000000000000009",
            "source": "human",
            "recorded_at": {"commit": SHA, "graph_commit": None},
            "reason": "why",
        }
    event.update(BLOCK)
    expect_error(event, kind, E_LAYER2_SCHEMA)


def test_layer2_values_must_be_quoted():
    text = "\n".join(
        [
            "---",
            "format_version: 2",
            f'id: "{ULID_L1}"',
            f'lineage: "{ULID_L1}"',
            "kind: claim",
            "class: semantic",
            "source: llm",
            'summary: "One line summary"',
            'statement: "Full statement."',
            "unanchored: true",
            'unanchored_reason: "no resolver"',
            "recorded_at:",
            f'  commit: "{SHA}"',
            "layer: 2",
            "origin: redwood-bf-triage",
            'entry_kind: "mechanism"',
            'task_id: "BF-1234"',
            'revision: "v8.0.3-rc2"',
            'error_class: "CSFLE-range"',
            "---",
            "",
        ]
    )
    with pytest.raises(CheckFailure) as exc:
        load_frontmatter(text, "test.md")
    assert exc.value.diag.code == E_CANON_QUOTE
    assert "origin" in exc.value.diag.message


# --- Per-file format versioning (docs/FORMAT_AMENDMENT_LAYER2.md §2.1) ----


def test_layer2_claim_carries_version_2():
    data = layer2_claim(ULID_L1)
    assert data["format_version"] == LAYER2_FORMAT_VERSION == 2
    record = validate(data, "claim")
    assert record.layer == 2


def test_layer2_with_version_1_rejected():
    """A layer-2 entry written with format_version 1 is rejected — the
    version bump is how an old install refuses the file cleanly."""
    data = layer2_claim(ULID_L1, format_version=1)
    expect_error(data, "claim", E_LAYER2_SCHEMA)


def test_layer1_claim_with_version_2_rejected():
    """format_version 2 MUST carry layer: 2 with the full block OR class:
    decision — a plain layer-1 semantic claim stays at version 1."""
    data = make_claim(ULID_L1, format_version=2)
    expect_error(data, "claim", E_LAYER2_SCHEMA)


def test_layer1_marking_fields_with_version_2_rejected():
    data = make_claim(ULID_L1, format_version=2, layer=1)
    expect_error(data, "claim", E_LAYER2_SCHEMA)
    data = layer2_claim(ULID_L1, format_version=2)
    data.pop("error_class")  # v2 but an incomplete block
    expect_error(data, "claim", E_LAYER2_SCHEMA)


def test_version_2_non_claim_rejected():
    data = make_doubt(
        "01J8Z3K0000000000000000009", ULID_L1, ULID_L1, format_version=LAYER2_FORMAT_VERSION
    )
    expect_error(data, "doubt", E_LAYER2_SCHEMA)


def test_mixed_base_v1_and_v2_indexes_and_searches(base, repo, home):
    """A base may mix v1 (layer-1) and v2 (layer-2) files — nothing else about
    version 1 changes: both index and search correctly."""
    write_event(base, L2_REL, make_claim(ULID_L2, summary="A plain layer-1 claim"))
    write_event(base, CLAIM_REL, layer2_claim(ULID_L1))
    result = check_base(base)
    assert result.errors == []
    indexed = build_index(base, repo)
    assert indexed.errors == []
    hits, total, _ = search_layer2_capped(indexed.db_path, {})
    assert [h.lineage for h in hits] == [ULID_L1] and total == 1
    hits, _, _ = search_index_capped(indexed.db_path, "*")
    assert {h.lineage for h in hits} == {ULID_L1, ULID_L2}


def test_old_reader_rejects_v2_file_cleanly(monkeypatch):
    """An old masora (supporting only major 1) refuses a v2 layer-2 file via
    the existing unsupported-version path — one clean E-VERSION naming the
    seen version, never field-by-field unknown-field noise."""
    import masora.schema as schema_mod

    monkeypatch.setattr(schema_mod, "SUPPORTED_FORMAT_VERSIONS", frozenset({1}))
    with pytest.raises(CheckFailure) as exc:
        schema_mod.validate_event(layer2_claim(ULID_L1), "claim", "test.md")
    assert exc.value.diag.code == E_VERSION
    assert "unsupported format_version 2" in exc.value.diag.message
    assert "supported majors: [1]" in exc.value.diag.message
    assert "outdated masora binary" in exc.value.diag.message


# --- Checker: folding like layer 1 + unanchored warning --------------------


def test_layer2_unanchored_warns(base):
    write_event(base, CLAIM_REL, layer2_claim(ULID_L1))
    result = check_base(base)
    codes = [d.code for d in result.diags]
    assert W_LAYER2_UNANCHORED in codes
    assert result.exit_code() == 2  # warnings only


def test_layer2_lineage_folds_like_layer1(base):
    """Verify, refute and dedup behave identically on a layer-2 lineage — the
    marking carries no fold semantics (the amendment's core invariant)."""
    uid = ULID_L1
    vid = "01J8Z3K0000000000000000009"
    write_event(
        base,
        CLAIM_REL,
        make_claim(
            uid,
            format_version=LAYER2_FORMAT_VERSION,
            layer=2,
            **BLOCK,
        ),
    )
    write_event(base, VERIFY_REL, make_verify(vid, uid, uid))
    result = check_base(base)
    assert result.errors == []
    envelope = next(e for e in result.envelopes if e["lineage"] == uid)
    assert envelope["verification"]["status"] == "verified"
    assert envelope["verification"]["source"] == "llm"


# --- Index v8 + keyed filter ----------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    return path


def db_rows(db: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_index_v8_stamps_and_columns(base, repo, home):
    write_event(base, CLAIM_REL, layer2_claim(ULID_L1))
    write_event(base, L2_REL, make_claim(ULID_L2))
    result = build_index(base, repo)
    assert result.errors == []
    rows = db_rows(
        result.db_path,
        "SELECT version, layer, origin, entry_kind, task_id, revision, error_class,"
        " reprocase FROM versions ORDER BY version",
    )
    assert rows[0][0] == ULID_L1
    assert rows[0][1:] == (
        2,
        "redwood-bf-triage",
        "mechanism",
        "BF-1234",
        "v8.0.3-rc2",
        "CSFLE-range",
        None,
    )
    assert rows[1][1:] == (1, None, None, None, None, None, None)
    stored = db_rows(result.db_path, "SELECT value FROM meta WHERE key = 'schema_version'")
    assert stored == [(SCHEMA_VERSION,)]
    assert SCHEMA_VERSION == "9"


def test_keyed_filter_finds_layer2_entries(base, repo, home):
    write_event(base, CLAIM_REL, layer2_claim(ULID_L1))
    write_event(base, L2_REL, make_claim(ULID_L2, summary="A plain layer-1 claim"))
    result = build_index(base, repo)
    hits, total, hidden = search_layer2_capped(result.db_path, {"task_id": "BF-1234"})
    assert [h.lineage for h in hits] == [ULID_L1]
    assert total == 1 and hidden == 0
    hit = hits[0]
    assert hit.layer == 2 and hit.error_class == "CSFLE-range"
    assert hit.entry_kind == "mechanism" and hit.revision == "v8.0.3-rc2"
    assert "layer2:" in hit.layer2_provenance_line
    # full key narrows; a wrong key matches nothing
    hits, total, _ = search_layer2_capped(
        result.db_path, {"task_id": "BF-1234", "revision": "v8.0.3-rc2"}
    )
    assert total == 1
    hits, total, _ = search_layer2_capped(result.db_path, {"task_id": "BF-other"})
    assert hits == [] and total == 0
    # layer-1 content is invisible to the keyed lookup
    hits, total, _ = search_layer2_capped(result.db_path, {})
    assert [h.lineage for h in hits] == [ULID_L1]
    # and the plain FTS still reaches both lineages
    hits, _, _ = search_index_capped(result.db_path, "*")
    assert {h.lineage for h in hits} == {ULID_L1, ULID_L2}


def test_keyed_filter_malformed_refused(base, repo, home):
    from masora.index import IndexingError

    write_event(base, CLAIM_REL, layer2_claim(ULID_L1))
    result = build_index(base, repo)
    for bad in ({"nope": "x"}, {"task_id": ""}, {"task_id": 3}):
        with pytest.raises(IndexingError) as exc:
            search_layer2_capped(result.db_path, bad)
        assert exc.value.diag.code == E_KEYED_LAYER


def test_cli_search_keyed_layer2(base, repo, home, capsys):
    write_event(base, CLAIM_REL, layer2_claim(ULID_L1))
    write_event(base, L2_REL, make_claim(ULID_L2, summary="A plain layer-1 claim"))
    assert main(["index", str(base), "--repo", str(repo)]) in (
        0,
        2,
    )  # exit 2: the unanchored warning rides along
    code = main(["search", str(base), "--layer2-task-id", "BF-1234", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "1 match(es) in 1 lineage(s)" in out
    assert "layer2: origin=redwood-bf-triage entry_kind=mechanism" in out
    assert "task_id=BF-1234" in out

    code = main(["search", str(base), "--layer2-task-id", "zzz", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0 and "no results" in out

    # --symbol and the layer-2 filters are mutually exclusive (argparse refusal)
    with pytest.raises(SystemExit):
        main(
            [
                "search",
                str(base),
                "--layer2-task-id",
                "BF-1234",
                "--symbol",
                "x",
                "--repo",
                str(repo),
            ]
        )


def test_cli_search_layer2_query_anded(base, repo, home, capsys):
    write_event(base, CLAIM_REL, layer2_claim(ULID_L1))
    write_event(base, L2_REL, layer2_claim(ULID_L2, summary="Unrelated failure signature"))
    assert main(["index", str(base), "--repo", str(repo)]) in (
        0,
        2,
    )  # exit 2: the unanchored warning rides along
    code = main(["search", str(base), "resume token", "--layer2", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert "1 match(es)" in out and ULID_L1 in out


# --- Facts: layer-1-only injection -----------------------------------


def test_facts_excludes_layer2_lineages(tmp_path, home, capsys, monkeypatch):
    """Decision 1: `masora facts` (the cppgraph injection) emits layer-2
    entries NEVER — layer-1 content only; layer-2 is reachable through the
    keyed search filter."""
    import json

    from masora.config import bases_root

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "engine.cpp").write_text("void f() {}\n", encoding="utf-8")
    repo.joinpath(".cppgraph").mkdir()

    def git(*args: str) -> str:
        import subprocess

        from masora.sync import git_env

        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            env=git_env(),
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Masora Test")
    git("config", "user.email", "masora@example.invalid")
    git("add", "-A")
    git("commit", "-m", "src")
    git("rev-parse", "HEAD")

    base = bases_root() / "base"
    base.mkdir(parents=True)
    (base / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    (home / "config.toml").write_text(
        'default_base = "base"\n\n[bases.base]\nremote = "git@github.internal:org/base.git"\n',
        encoding="utf-8",
    )
    write_event(base, CLAIM_REL, make_claim(ULID_L1, summary="Layer-1 fact rides the injection"))
    write_event(base, L2_REL, layer2_claim(ULID_L2))
    assert build_index(base, repo).errors == []

    from masora.facts import _facts

    document = _facts(repo, None)
    summaries = [f["summary"] for f in document["facts"]]
    assert summaries == ["Layer-1 fact rides the injection"]
    assert json.dumps(summaries)  # shape guard: the document is JSON-serializable


def test_write_path_accepts_layer2_claim(base):
    """The ordinary write path (write_and_check) accepts a complete layer-2
    marking — the all-or-nothing rule is what refuses half-marked entries."""
    from masora.write import write_and_check

    shared = check_base(base)
    rel, _warnings = write_and_check(base, layer2_claim(ULID_L1), shared=shared)
    assert (base / rel).is_file()


def test_backfill_shape_via_evidence(base):
    """Backfill (docs/FORMAT_AMENDMENT_LAYER2.md §6): a retroactive entry for a
    PAST incident carries its fix reference as free-string evidence — no new
    mechanism, ordinary claim validation."""
    data = layer2_claim(
        ULID_L1,
        evidence=[
            "fix commit: 9a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b",
            "PR: org/repo#1234",
            "test: mongo/resume_token_test.cpp::shard_key_change",
        ],
    )
    record = validate_event(data, "claim", "backfill.md")
    assert record.layer == 2
    assert record.task_id == "BF-1234"


# --- MCP search layer2 mapping ---------------------------------------


def test_mcp_layer2_filter_mapping_validation():
    from masora.mcp import _layer2_filter_mapping
    from masora.write import WriteError

    assert _layer2_filter_mapping(None) is None
    assert _layer2_filter_mapping({}) == {}
    assert _layer2_filter_mapping({"task_id": "BF-1"}) == {"task_id": "BF-1"}
    for bad in ({"nope": "x"}, {"task_id": ""}, {"task_id": 3}, "task_id"):
        with pytest.raises(WriteError) as exc:
            _layer2_filter_mapping(bad)
        assert exc.value.diags[0].code == E_KEYED_LAYER
