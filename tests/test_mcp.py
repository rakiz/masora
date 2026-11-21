"""Tests for `masora mcp` (subprocess-driven stdio server, hermetic MASORA_HOME)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import (
    SHA,
    ULID_L1,
    ULID_L2,
    anchor,
    fingerprint_doc,
    install_stub_cppgraph,
    install_stub_graph,
    make_claim,
    make_doubt,
    make_same_as,
    make_verify,
    write_event,
)

from masora.audit import STATEMENT_MAX
from masora.checker import check_base
from masora.cli import main
from masora.frontmatter import load_frontmatter
from masora.index import (
    SCHEMA_VERSION,
    build_index,
    index_db_path,
    normalize_source,
    search_layer2_capped,
    stale_omitted_line,
)
from masora.sync import git_env
from masora.ulid import new_ulid
from masora.write import WriteError, records, write_and_check

REPO_ROOT = Path(__file__).resolve().parents[1]
PIN = "2025-06-18"
SERVER_CODE = "import sys; from masora.cli import main; sys.exit(main(['mcp']))"

SYM_A = "scip-clang cxx . . mongo/Engine#start()."
SYM_B = "scip-clang cxx . . mongo/Engine#stop()."
SYM_C = "scip-clang cxx . . mongo/Util#tick()."
SOURCE = """namespace mongo {
void Engine::start() {
    stop();
    tick();
}
void Engine::stop() {
}
void Util::tick() {
}
}
"""


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


class Server:
    def __init__(self, env: dict):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", SERVER_CODE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
        )

    def send(self, line: str) -> None:
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def recv(self) -> dict:
        line = self.proc.stdout.readline()
        assert line, "server closed the stream"
        return json.loads(line)

    def request(self, method: str, params: dict | None = None, id: int = 1) -> dict:
        message: dict = {"jsonrpc": "2.0", "id": id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(json.dumps(message))
        return self.recv()

    def notify(self, method: str, params: dict | None = None) -> None:
        message: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(json.dumps(message))

    def call(self, name: str, arguments: dict, id: int = 1) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments}, id=id)

    def ready(self) -> None:
        response = self.request("initialize", {"protocolVersion": PIN})
        assert response["result"]["protocolVersion"] == PIN
        self.notify("notifications/initialized")

    def tool(self, name: str, arguments: dict) -> tuple[str, bool]:
        response = self.call(name, arguments)
        assert "result" in response, response
        return response["result"]["content"][0]["text"], response["result"].get("isError", False)

    def finish(self) -> tuple[int, str]:
        self.proc.stdin.close()
        self.proc.wait(timeout=15)
        return self.proc.returncode, self.proc.stderr.read()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def env(home: Path, monkeypatch, stub_bin) -> dict:
    value = dict(os.environ)
    value["MASORA_HOME"] = str(home)
    value["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + value.get("PYTHONPATH", "")
    # the stub `cppgraph` bin dir leads the PATH of BOTH the server process
    # and the test process (the suite never depends on a real cppgraph)
    value["PATH"] = f"{stub_bin}{os.pathsep}{value.get('PATH', '')}"
    monkeypatch.setenv("PATH", value["PATH"])
    monkeypatch.setenv("MASORA_HOME", str(home))
    return value


@pytest.fixture
def server(env):
    proc = Server(env)
    yield proc
    if proc.proc.poll() is None:
        proc.proc.stdin.close()
        proc.proc.wait(timeout=15)


@pytest.fixture
def code_repo(stub_bin, tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "mongo").mkdir(parents=True)
    (repo / "mongo" / "engine.cpp").write_text(SOURCE, encoding="utf-8")
    repo.joinpath(".cppgraph").mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Masora Test")
    git(repo, "config", "user.email", "masora@example.invalid")
    git(repo, "remote", "add", "origin", "git@github.internal:org/proj.git")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "src")
    head = git(repo, "rev-parse", "HEAD")
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    return repo, head


@pytest.fixture
def base(tmp_path: Path) -> Path:
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    git(base_dir, "init", "-b", "main")
    git(base_dir, "config", "user.name", "Masora Test")
    git(base_dir, "config", "user.email", "masora@example.invalid")
    (base_dir / "base.toml").write_text('name = "test-base"\n', encoding="utf-8")
    git(base_dir, "add", "-A")
    git(base_dir, "commit", "-m", "init")
    return base_dir


def note_args(repo: Path, base_dir: Path | None, **overrides) -> dict:
    args = {
        "statement": "start() must run before stop() in bring-up.",
        "summary": "Bring-up order: start before stop",
        "repo_root": str(repo),
        "base": str(base_dir) if base_dir is not None else None,
        "anchors": [SYM_A, "tick"],
    }
    args.update(overrides)
    return args


def later_ulid(uid: str) -> str:
    candidate = new_ulid()
    while candidate <= uid:
        candidate = new_ulid()
    return candidate


def write_v2(base_dir: Path, v1_rel: str, v2_id: str) -> str:
    month, lineage = v1_rel.split("/")[:2]
    v1 = load_frontmatter((base_dir / v1_rel).read_text(encoding="utf-8"), v1_rel)
    v2_rel = f"{month}/{lineage}/{v2_id}.claim.md"
    write_event(
        base_dir,
        v2_rel,
        make_claim(
            v2_id,
            lineage=v1["lineage"],
            reason="v2: the code changed",
            anchors=v1["anchors"],
            summary="Second version",
        ),
    )
    return v2_rel


def test_handshake_tools_list_shape(server):
    response = server.request("initialize", {"protocolVersion": PIN})
    assert response["result"]["protocolVersion"] == PIN
    assert response["result"]["serverInfo"]["name"] == "masora"
    assert response["result"]["capabilities"] == {"tools": {}}
    server.notify("notifications/initialized")
    listing = server.request("tools/list")
    assert [tool["name"] for tool in listing["result"]["tools"]] == [
        "note",
        "resolve_anchors",
        "verify",
        "doubt",
        "undoubt",
        "refute",
        "unrefute",
        "search",
        "list_stale",
        "explain",
        "history",
        "recheck",
    ]
    schemas = {tool["name"]: tool["inputSchema"] for tool in listing["result"]["tools"]}
    assert schemas["note"]["required"] == ["statement", "summary", "repo_root"]
    assert schemas["resolve_anchors"]["required"] == ["anchors", "repo_root"]
    assert schemas["verify"]["required"] == ["id", "evidence", "repo_root"]
    assert schemas["doubt"]["required"] == ["id", "reason", "repo_root"]
    assert schemas["undoubt"]["required"] == ["id", "reason", "repo_root"]
    assert schemas["refute"]["required"] == ["id", "reason", "repo_root"]
    assert schemas["unrefute"]["required"] == ["id", "reason", "repo_root"]
    assert schemas["search"]["required"] == []
    assert schemas["list_stale"]["required"] == []
    assert schemas["history"]["required"] == ["id"]
    assert all(schema["additionalProperties"] is False for schema in schemas.values())


def test_note_schema_states_the_summary_statement_split(server):
    server.ready()
    listing = server.request("tools/list")
    note = next(tool for tool in listing["result"]["tools"] if tool["name"] == "note")
    description = note["inputSchema"]["description"]
    assert (
        "summary is the injected one-liner (<= 120 characters, this is what cppgraph surfaces)"
        ", statement is the full text (no hard limit, but keep it atomic and tight — above"
        f" {STATEMENT_MAX} characters the sync-time stacking audit refuses publication by"
        " default, E-SYNC-STACKED)"
    ) in description
    assert "questions (optional, 1-5) are the reader queries this claim answers" in description
    assert (
        "Prefer atomic claims — split multi-part knowledge into several notes"
        " (a block claim is all-or-nothing to verify, to stale and to refute)" in description
    )
    assert (
        "Resolve symbol identities with the code graph (cppgraph find/explain) first;"
        " pass exact identities or name fragments — ambiguous/not_found returns candidates"
    ) in description
    assert "content is written in English" in description


def test_note_proof_query_description_ops_match_the_schema():
    """The proof_query description's op set is derived-drift-pinned against
    `schema.EXPECT_OPS`: the description must carry exactly the schema's ops
    (sorted alternation) with the per-op value types — a new or removed op
    breaks the pin until the description moves with it."""
    from masora.mcp import TOOLS
    from masora.schema import EXPECT_OPS

    note = next(tool for tool in TOOLS if tool["name"] == "note")
    description = note["inputSchema"]["properties"]["proof_query"]["description"]
    alternation = "|".join(f'"{op}"' for op in sorted(EXPECT_OPS))
    assert alternation in description
    assert 'value: ["<scip symbol>"…] for set-equality and superset' in description
    assert "a non-negative int for count" in description


def test_initialize_negotiates_other_version(server):
    response = server.request("initialize", {"protocolVersion": "1999-01-01"})
    assert response["result"]["protocolVersion"] == PIN
    assert response["result"]["serverInfo"]["name"] == "masora"
    assert server.request("tools/list", id=2)["id"] == 2


def test_initialize_malformed_params_refused(server):
    assert server.request("initialize", {})["error"]["code"] == -32602
    assert server.request("initialize", {"protocolVersion": 42})["error"]["code"] == -32602
    assert (
        server.request("initialize", {"protocolVersion": PIN})["result"]["protocolVersion"] == PIN
    )


def test_unknown_method_and_notification_shapes(server):
    server.notify("notifications/initialized")
    assert server.request("resources/list")["error"]["code"] == -32601
    server.notify("some/unknownNotification")
    assert server.request("tools/list", id="x")["id"] == "x"


def test_malformed_json_survives_and_reports(server):
    server.send('{"jsonrpc": "2.0", "oops')
    response = server.recv()
    assert response["error"]["code"] == -32700
    assert response["id"] is None
    assert server.request("tools/list", id=2)["id"] == 2
    code, stderr = server.finish()
    assert code == 0
    assert "W-MCP-PROTO" in stderr


def test_non_object_line_is_invalid_request(server):
    server.send("42")
    assert server.recv()["error"]["code"] == -32600
    server.send('{"jsonrpc": "2.0", "id": 3}')
    assert server.recv()["error"]["code"] == -32600


def test_unknown_tool_is_invalid_params(server):
    response = server.call("nope", {})
    assert response["error"]["code"] == -32602
    assert "nope" in response["error"]["message"]


def test_note_happy_path_writes_canonical_event(server, code_repo, base):
    repo, head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False
    lines = text.splitlines()
    assert lines[0].startswith("wrote 2026-")
    uid = next(line for line in lines if line.startswith("id ")).split()[1]
    lineage = next(line for line in lines if line.startswith("lineage ")).split()[1]
    assert uid == lineage
    rel = lines[0].removeprefix("wrote ")
    assert rel == (
        f"{datetime.now(UTC).strftime('%Y-%m')}/bring-up-order-start-before-{uid}/{uid}.claim.md"
    )
    path = base / rel
    assert path.is_file()
    raw = path.read_text(encoding="utf-8")
    assert raw.startswith("---\n") and raw.endswith("---\n")
    assert f'id: "{uid}"' in raw and 'kind: "claim"' in raw
    data = load_frontmatter(raw, rel)
    assert data["class"] == "semantic" and data["source"] == "llm"
    assert data["summary"] == "Bring-up order: start before stop"
    assert data["recorded_at"] == {"commit": head, "graph_commit": head}
    assert data["unanchored"] is False
    assert [anchor["identity"] for anchor in data["anchors"]] == [SYM_A, SYM_C]
    first = data["anchors"][0]
    assert first["fingerprint"] == digest(normalize_source("\n".join(SOURCE.splitlines()[1:5])))
    assert first["snapshot"]["edges"] == digest("\n".join(sorted([SYM_B, SYM_C])))
    assert first["snapshot"]["neighbours"] == {
        SYM_B: digest(""),
        SYM_C: digest(""),
    }
    assert check_base(base).errors == []


def test_note_stamps_lines_fork_points_from_the_code_checkout(server, code_repo, base):
    repo, head = code_repo
    # The FIXED capture set (HEAD upstream + default branch, FORMAT.md §4):
    # provide both refs locally — the fake ssh remote must never be contacted.
    git(repo, "update-ref", "refs/remotes/origin/main", head)
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(repo, "config", "branch.main.remote", "origin")
    git(repo, "config", "branch.main.merge", "refs/heads/main")
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    raw = (base / rel).read_text(encoding="utf-8")
    data = load_frontmatter(raw, rel)
    # Tool-captured (FORMAT.md §4): merge-base with the fixed ref set, quoted;
    # the two refs deduplicate to one line.
    assert data["recorded_at"]["lines"] == {"origin/main": head}
    assert '"origin/main":' in raw
    assert check_base(base).errors == []


def test_write_tools_expose_no_lines_argument(server):
    """The stamp is captured by the TOOL — there is no agent-facing argument
    for it on any write tool (MASORA_DESIGN.md §12.16(m))."""
    server.ready()
    listing = server.request("tools/list")
    schemas = {tool["name"]: tool["inputSchema"] for tool in listing["result"]["tools"]}
    for name in ("note", "verify", "doubt", "undoubt", "refute", "unrefute"):
        assert "lines" not in schemas[name].get("properties", {})


def test_note_human_source_is_refused_from_mcp(server, code_repo, base):
    """H4: human provenance is a local CLI act with interactive confirmation —
    a tool call (forgeable by a prompt-injected agent) must not sign it."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, source="human"))
    assert is_error is True
    assert "E-MCP-HUMAN" in text
    assert "interactive confirmation" in text
    assert not list(base.rglob("*.md"))


def test_note_human_name_absent_when_git_config_unset(code_repo, env, tmp_path, monkeypatch):
    """The human self-signing logic (unit level): the MCP surface refuses
    human; the git-config signing stays with the local CLI write path."""
    repo, _head = code_repo
    from masora.mcp import _apply_provenance

    data: dict = {"source": "human"}
    _apply_provenance(data, repo, "human", None, None)
    assert data.get("name") == "Masora Test"

    bare = tmp_path / "bare-base"
    bare.mkdir()
    (bare / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    git(bare, "init", "-b", "main")
    git(bare, "add", "-A")
    # one-off identity for the commit only: the repo config stays without user.name
    git(
        bare,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "init",
    )
    # Hermetic read: hide the developer's global git identity.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    data: dict = {"source": "human"}
    _apply_provenance(data, bare, "human", None, None)
    assert "name" not in data


def test_note_llm_name_and_effort_from_tool_params(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, name="glm-5p3-flash", effort="high"))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["source"] == "llm"
    assert data["name"] == "glm-5p3-flash"
    assert data["effort"] == "high"


LAYER2_MARKING = {
    "origin": "redwood-bf-triage",
    "entry_kind": "known_issue",
    "task_id": "BF-1234",
    "revision": "r2026.40.1",
    "error_class": "index-stale",
}


def test_note_evidence_rides_a_layer2_claim(server, code_repo, base):
    """The MCP note surface must transmit `evidence` (the layer-2 fix-reference
    carrier, docs/FORMAT_AMENDMENT_LAYER2.md §6): written lines land verbatim
    in the event file (previously only schema.py accepted it)."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "note",
        note_args(
            repo,
            base,
            **LAYER2_MARKING,
            evidence=[
                "fix commit: 9a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b",
                "PR: org/repo#1234",
            ],
        ),
    )
    assert is_error is False, text
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["layer"] == 2
    assert data["evidence"] == [
        "fix commit: 9a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b",
        "PR: org/repo#1234",
    ]
    assert check_base(base).errors == []


def test_note_evidence_on_a_layer1_claim_is_refused(server, code_repo, base):
    """Pin the layer-1 refusal through the note surface (not just schema-level):
    E-LAYER2-SCHEMA and nothing written."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, evidence=["fix commit: abc"]))
    assert is_error is True
    assert "E-LAYER2-SCHEMA" in text
    assert not list(base.rglob("*.md"))


def test_note_empty_evidence_list_writes_no_field(server, code_repo, base):
    """Empty/absent evidence = null: an empty list writes no `evidence` field."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, evidence=[]))
    assert is_error is False, text
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert "evidence" not in data
    assert check_base(base).errors == []


def test_note_effort_on_human_source_refused(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    # H4 first: human is refused outright from MCP (before provenance checks).
    text, is_error = server.tool("note", note_args(repo, base, source="human", effort="high"))
    assert is_error is True
    assert "E-MCP-HUMAN" in text
    assert not list(base.rglob("*.md"))


def test_verify_effort_on_human_source_refused(server, code_repo, base):
    """Human source is refused at the MCP gate (H4); effort-on-human stays
    refused at the provenance layer for the local CLI path (unit level)."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
            "source": "human",
            "effort": "low",
        },
    )
    assert is_error is True
    assert "E-MCP-HUMAN" in text
    assert not list(base.rglob("*.verify.md"))
    # effort-on-human remains refused at the provenance layer (E-PROVENANCE,
    # pinned in tests/test_schema.py) for the local CLI write path.


def test_verify_graph_source_not_writable_via_mcp(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
            "source": "graph",
        },
    )
    assert is_error is True
    assert "E-MCP-ARGS" in text and "source" in text
    assert not list(base.rglob("*.verify.md"))


def test_verify_human_source_is_refused_from_mcp(server, code_repo, base):
    """H4: a verification is the trust act — `source: human` on it must not be
    writable by a tool call."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["I read the code"],
            "repo_root": str(repo),
            "base": str(base),
            "source": "human",
        },
    )
    assert is_error is True
    assert "E-MCP-HUMAN" in text
    assert not list(base.rglob("*.verify.md"))
    # The verified(human) rendering stays covered at the unit level (the fold):
    # a hand-made human verify renders verified(human) — see tests/test_index.py.
    assert not list(base.rglob("*.verify.md"))


def test_verify_llm_effort_recorded_and_rendered(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["replay: 2 edges, expected 2"],
            "repo_root": str(repo),
            "base": str(base),
            "name": "glm-5p3-flash",
            "effort": "medium",
        },
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["source"] == "llm" and data["name"] == "glm-5p3-flash"
    assert data["effort"] == "medium"
    (status,) = build_index(base, repo).statuses
    assert status.verification == "verified(llm)"


def test_note_behind_head_graph_refuses_and_writes_nothing(server, code_repo, base, stub_bin):
    repo, _head = code_repo
    marker = repo / ".cppgraph" / "behind.graph.db"
    marker.touch()
    os.utime(marker, (2_000_000_000, 2_000_000_000))
    # the newest store is indexed at an old commit — the §5.2 refusal
    install_stub_cppgraph(stub_bin, fingerprint_doc(repo, SHA, {}, []))
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is True
    assert "E-GRAPH-STALE" in text and "re-index" in text
    # the remedy names the OWNER (the session owner — the SessionStart hook
    # rebuilds masora's indexes, never the cppgraph store) and the
    # session-reload step; the agent must not rerun the re-index itself
    assert "the session owner owns the cppgraph re-index" in text
    assert "SessionStart" not in text
    assert "/mcp reload" in text
    assert not list(base.rglob("*.md"))


def test_note_without_graph_refuses_anchors_but_writes_unanchored(server, tmp_path, base):
    repo = tmp_path / "nograph"
    (repo / "mongo").mkdir(parents=True)
    (repo / "mongo" / "engine.cpp").write_text(SOURCE, encoding="utf-8")
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Masora Test")
    git(repo, "config", "user.email", "masora@example.invalid")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "src")
    head = git(repo, "rev-parse", "HEAD")
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is True
    assert "E-GRAPH-ABSENT" in text and "re-index" in text
    # the synthesized store-absent sentence is present (no registry reason
    # exists for a missing store)
    assert "no graph to resolve against" in text
    anchored_path = list(base.rglob("*.md"))
    assert anchored_path == []
    text, is_error = server.tool(
        "note",
        note_args(repo, base, anchors=None, unanchored=True, unanchored_reason="no anchor applies"),
    )
    assert is_error is False
    (rel_line,) = [line for line in text.splitlines() if line.startswith("wrote ")]
    data = load_frontmatter(
        (base / rel_line.removeprefix("wrote ")).read_text(encoding="utf-8"), "x"
    )
    assert data["unanchored"] is True
    assert data["anchors"] == []
    assert data["unanchored_reason"] == "no anchor applies"
    assert data["recorded_at"]["commit"] == head
    assert data["recorded_at"]["graph_commit"] is None
    assert check_base(base).errors == []


def test_note_fragment_anchor_resolves_unique_and_ambiguous(server, code_repo, base):
    """Write-time fragment resolution via `cppgraph find --json`: a unique
    fragment stores the exact identity; an ambiguous one names the
    candidates (E-MCP-ANCHOR — the user re-invokes with one, never a
    guess); a fragment matching nothing is not found."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, anchors=["tick"]))
    assert is_error is False, text
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    (anchor_row,) = data["anchors"]
    assert anchor_row["identity"] == SYM_C  # the exact resolved identity
    assert anchor_row["fingerprint"] is not None
    text, is_error = server.tool("note", note_args(repo, base, anchors=["Engine"]))
    assert is_error is True
    assert "E-MCP-ANCHOR" in text
    assert SYM_A in text and SYM_B in text  # the candidates are listed
    assert len(list(base.rglob("*.claim.md"))) == 1  # nothing new written
    text, is_error = server.tool("note", note_args(repo, base, anchors=["no-such-symbol"]))
    assert is_error is True
    assert "E-MCP-ANCHOR" in text and "not found" in text


def test_note_leading_dash_anchor_refused_with_the_flag_reason(server, code_repo, base):
    """A fragment beginning with '-' would parse as a cppgraph FLAG: refused
    explicitly with the stated reason — never spawned, never 'not found'
    without a why."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, anchors=["-tick"]))
    assert is_error is True
    assert "E-MCP-ANCHOR" in text and "flag" in text
    assert len(list(base.rglob("*.claim.md"))) == 0


def test_note_unknown_anchor_refused(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, anchors=["no-such-symbol"]))
    assert is_error is True
    assert "E-MCP-ANCHOR" in text and "not found" in text

    assert not list(base.rglob("*.md"))


def test_note_reports_all_field_failures_in_one_pass(server, code_repo, base):
    """Every bad field reports in ONE response — a bad anchor ref, a summary
    over 120 chars and a proof_query on a semantic claim all surface at once,
    so one resubmission fixes everything (nothing is written)."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "note",
        note_args(
            repo,
            base,
            anchors=["no-such-symbol"],
            summary="x" * 121,
            proof_query={"tool": "cppgraph.calls"},
        ),
    )
    assert is_error is True
    assert "E-MCP-ANCHOR" in text and "not found" in text
    assert "E-SUMMARY" in text
    assert "E-PROOFQUERY" in text
    assert not list(base.rglob("*.md"))


def test_resolve_anchors_resolves_dry_and_reports_each_ref(server, code_repo, base):
    """The dry resolution tool reports one line per ref — resolved identity
    or refusal — through the SAME resolution step the note write path uses,
    and writes nothing (a refused note's anchors settle without resubmitting
    the note payload)."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("resolve_anchors", {"anchors": ["tick"], "repo_root": str(repo)})
    assert is_error is False
    assert text == f"resolved tick -> {SYM_C}"

    text, is_error = server.tool(
        "resolve_anchors", {"anchors": ["tick", "Engine"], "repo_root": str(repo)}
    )
    assert is_error is True
    assert f"resolved tick -> {SYM_C}" in text
    assert "E-MCP-ANCHOR" in text and "ambiguous" in text
    assert SYM_A in text and SYM_B in text  # the candidates are listed
    assert len(list(base.rglob("*.md"))) == 0

    text, is_error = server.tool(
        "resolve_anchors", {"anchors": ["no-such-symbol"], "repo_root": str(repo)}
    )
    assert is_error is True
    assert "E-MCP-ANCHOR" in text and "not found" in text


def test_note_mid_loop_provider_failure_keeps_the_collected_refusals():
    """A provider break mid-loop fails closed WITHOUT masking the refusals
    already collected: the provider error is raised WITH them (never a bare
    crash, never a dropped diagnostic)."""
    from masora.cppgraph import ProviderUnavailable, Resolution
    from masora.mcp import _resolve_anchors

    class _MidLoopBreak:
        @staticmethod
        def resolve(ref: str):
            if ref == "bad":
                return Resolution("not_found")
            if ref == "broken":
                raise ProviderUnavailable("the spawn broke mid-write")
            return Resolution("resolved", ref)

    with pytest.raises(WriteError) as exc:
        _resolve_anchors(_MidLoopBreak(), ["bad", "broken"])
    messages = [diag.message for diag in exc.value.diags]
    assert len(messages) == 2
    assert "not found" in messages[0]  # the collected refusal rides along
    assert "the spawn broke mid-write" in messages[1]


def test_resolve_anchors_did_you_mean_on_truncated_identity(server, code_repo, base):
    """A hash truncated while copying an identity from `find` is a verbatim
    exact-shaped id that serves no fingerprint: when it is a strict prefix of
    EXACTLY ONE existing id, the refusal names it (prefix match, never a
    fuzzy guess)."""
    repo, _head = code_repo
    truncated = SYM_A[: -len(").")]
    assert truncated.startswith("scip") and truncated != SYM_A
    server.ready()
    text, is_error = server.tool(
        "resolve_anchors", {"anchors": [truncated], "repo_root": str(repo)}
    )
    assert is_error is True
    assert "E-MCP-ANCHOR" in text and "did you mean" in text
    assert SYM_A in text
    assert len(list(base.rglob("*.md"))) == 0

    # fail-closed: an unknown id prefix-matches nothing — no suggestion, ever
    text, is_error = server.tool(
        "resolve_anchors", {"anchors": ["scip-clang cxx . . nope#f()."], "repo_root": str(repo)}
    )
    assert is_error is True
    assert "E-MCP-ANCHOR" in text and "did you mean" not in text


def test_note_requires_anchors_or_explicit_unanchored(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, anchors=None))
    assert is_error is True
    assert "E-MCP-ARGS" in text
    text, is_error = server.tool("note", note_args(repo, base, anchors=None, unanchored=True))
    assert is_error is True
    assert "E-MCP-ARGS" in text


def test_note_without_git_head_refused(server, tmp_path, base):
    plain = tmp_path / "plain"
    plain.mkdir()
    server.ready()
    text, is_error = server.tool(
        "note", note_args(plain, base, anchors=None, unanchored=True, unanchored_reason="r")
    )
    assert is_error is True
    assert "E-MCP-ARGS" in text and "HEAD" in text


def test_base_resolution_matrix(server, code_repo, tmp_path, home, base):
    repo, _head = code_repo
    server.ready()
    mapped = home / "bases" / "team"
    mapped.mkdir(parents=True)
    (mapped / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    (home / "config.toml").write_text(
        "[[mappings]]\n"
        'code_remote = "https://GitHub.internal/org/proj.git"\n'
        'bases = ["team"]\n\n'
        "[bases.team]\n"
        'remote = "git@github.internal:org/knowledge.git"\n',
        encoding="utf-8",
    )
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    assert (base / rel).is_file()
    assert not (mapped / rel).exists()
    text, is_error = server.tool("note", note_args(repo, None))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    assert (mapped / rel).is_file()
    assert not (base / rel).exists()

    solo = home / "bases" / "solo"
    solo.mkdir(parents=True)
    (solo / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    (home / "config.toml").write_text(
        'default_base = "solo"\n\n[bases.solo]\nremote = "git@github.internal:org/solo.git"\n',
        encoding="utf-8",
    )
    text, is_error = server.tool("note", note_args(repo, None))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    assert (solo / rel).is_file()


def test_base_refusal_asks_for_explicit_base_then_accepts_it(server, code_repo, home, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, None))
    assert is_error is True
    assert "E-MCP-NO-BASE" in text
    assert "run masora setup --base <url> in this checkout" in text
    assert "pass repo_root (the checkout you are asking about)" not in text
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False


def test_no_base_refusal_for_missing_repo_root_asks_for_the_repo(server):
    server.ready()
    text, is_error = server.tool("search", {"query": "bring"})
    assert is_error is True
    assert "E-MCP-NO-BASE" in text
    assert "pass repo_root (the checkout you are asking about)" in text
    assert "run masora setup --base <url> in this checkout" not in text


def test_resolve_base_on_a_non_git_root_says_not_a_checkout(tmp_path, monkeypatch):
    from masora.write import resolve_base

    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(WriteError) as exc:
        resolve_base(workspace, None)
    assert exc.value.code == "E-MCP-NO-BASE"
    assert "repo_root is not a Git checkout" in exc.value.diags[0].message
    assert "run masora setup" not in exc.value.diags[0].message


def test_resolve_base_without_origin_names_the_origin_remedy(tmp_path, monkeypatch):
    from masora.write import resolve_base

    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], capture_output=True, check=True)
    with pytest.raises(WriteError) as exc:
        resolve_base(repo, None)
    assert "the checkout has no readable origin, so mapping-based resolution is unavailable" in (
        exc.value.diags[0].message
    )
    assert "configure origin, configure default_base, or pass base explicitly" in (
        exc.value.diags[0].message
    )


def test_resolve_base_without_origin_with_default_base_succeeds(tmp_path, monkeypatch):
    from masora.write import resolve_base

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MASORA_HOME", str(home))
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], capture_output=True, check=True)
    mapped = home / "bases" / "solo"
    mapped.mkdir(parents=True)
    (mapped / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    (home / "config.toml").write_text(
        'default_base = "solo"\n\n[bases.solo]\nremote = "git@github.internal:org/solo.git"\n',
        encoding="utf-8",
    )

    assert resolve_base(repo, None) == mapped


def test_resolve_base_unmapped_origin_keeps_the_setup_remedy(tmp_path, monkeypatch):
    from masora.write import resolve_base

    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "git@github.internal:org/proj.git"],
        capture_output=True,
        check=True,
    )
    with pytest.raises(WriteError) as exc:
        resolve_base(repo, None)
    assert "run masora setup --base <url> in this checkout" in exc.value.diags[0].message
    assert "not a Git checkout" not in exc.value.diags[0].message


def test_resolve_base_explicit_base_wins_over_an_invalid_repo_root(tmp_path, base, monkeypatch):
    from masora.write import resolve_base

    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    assert resolve_base(workspace, str(base)) == base


def test_write_refuses_an_explicit_non_base_with_not_a_base(tmp_path, code_repo, monkeypatch):
    from masora.diagnostics import E_NOT_A_BASE
    from masora.write import write_and_check

    monkeypatch.setenv("MASORA_HOME", str(tmp_path / "home"))
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    data = make_claim(ULID_L1)
    with pytest.raises(WriteError) as exc:
        write_and_check(stranger, data)
    assert exc.value.code == E_NOT_A_BASE
    assert "run masora setup" not in exc.value.diags[0].message


def test_note_on_a_non_git_repo_root_says_not_a_checkout(server, tmp_path, home, base):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server.ready()
    text, is_error = server.tool("note", note_args(workspace, None))
    assert is_error is True
    assert "E-MCP-NO-BASE" in text
    assert "repo_root is not a Git checkout" in text
    assert "run masora setup" not in text


def test_base_refusal_for_unknown_explicit_base(server, code_repo, home, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, str(home / "missing")))
    assert is_error is True
    assert "E-MCP-NO-BASE" in text
    assert "run masora setup --base <url> in this checkout" not in text
    assert "pass repo_root (the checkout you are asking about)" not in text
    assert not list(base.rglob("*.md"))


def test_verify_round_trip_moves_index_status(server, code_repo, base):
    repo, head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["replay: 2 edges, expected 2"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    lines = text.splitlines()
    verify_id = lines[1].split()[1]
    rel = lines[0].removeprefix("wrote ")
    assert rel.endswith(f"{verify_id}.verify.md")
    assert (
        rel.rsplit("/", 1)[0] == note_text.splitlines()[0].removeprefix("wrote ").rsplit("/", 1)[0]
    )
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["targets"] == uid
    assert data["source"] == "llm"
    assert data["verified_at"] == {"commit": head, "graph_commit": head}
    assert sorted(data["snapshots"]) == sorted([SYM_A, SYM_C])
    assert data["snapshots"][SYM_A]["edges"] == digest("\n".join(sorted([SYM_B, SYM_C])))
    result = build_index(base, repo)
    assert result.errors == []
    (status,) = result.statuses
    assert status.resolution == "current"
    assert status.verification == "verified(llm)"
    assert status.displayed == uid


def test_verify_by_lineage_targets_displayed_version(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify", {"id": uid, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    lineage = text.splitlines()[2].split()[1]
    assert lineage == uid
    text, is_error = server.tool(
        "verify",
        {"id": lineage, "evidence": ["re-verified"], "repo_root": str(repo), "base": str(base)},
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["targets"] == uid


def test_verify_unknown_id(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "verify",
        {
            "id": "01J8Z3K0000000000000000009",
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is True
    assert "E-MCP-UNKNOWN-ID" in text


def test_verify_wrong_target_kind_is_arg_error(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    verify_id = text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify", {"id": verify_id, "evidence": ["x"], "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-ARGS" in text and "claim" in text


def test_verify_refuses_changed_fingerprints(server, code_repo, base, stub_bin):
    repo, head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    # the graph re-fingerprints the drifted working tree (the stub
    # recomputes its document from the repo files, like the real command)
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    text, is_error = server.tool(
        "verify", {"id": uid, "evidence": ["x"], "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-DRIFT" in text and "new claim version" in text
    assert not list(base.rglob("*.verify.md"))


def test_doubt_round_trip_through_index(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    verify_text, _ = server.tool(
        "verify", {"id": uid, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)}
    )
    verify_id = verify_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "doubt",
        {
            "id": verify_id,
            "reason": "I ran the case; the summary overstates it.",
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    doubt_id = text.splitlines()[1].split()[1]
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "doubt" and data["targets"] == verify_id and data["source"] == "llm"
    (status,) = build_index(base, repo).statuses
    assert status.doubted is True
    text, is_error = server.tool(
        "undoubt",
        {"id": doubt_id, "reason": "Re-ran: it holds.", "repo_root": str(repo), "base": str(base)},
    )
    assert is_error is False
    (status,) = build_index(base, repo).statuses
    assert status.doubted is False
    assert status.verification == "verified(llm)"


def test_doubt_by_lineage_resolves_active_verify(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    server.tool(
        "verify", {"id": uid, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)}
    )
    text, is_error = server.tool(
        "doubt", {"id": uid, "reason": "Doubtful.", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "doubt"
    assert data["targets"] != uid


def test_doubt_without_active_verify_refused(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "doubt", {"id": uid, "reason": "Doubtful.", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-UNKNOWN-ID" in text and "no active verify" in text
    assert not list(base.rglob("*.doubt.md"))


def test_undoubt_requires_doubt_id(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    server.tool(
        "verify", {"id": uid, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)}
    )
    text, is_error = server.tool(
        "undoubt", {"id": uid, "reason": "x", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-ARGS" in text and "doubt" in text


def test_refute_round_trip_through_index(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "refute",
        {
            "id": uid,
            "reason": "Contradicted by replay: the callee list changed.",
            "repo_root": str(repo),
            "base": str(base),
            "evidence": ["cppgraph .calls replay: 0 of 2 edges"],
        },
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "refute" and data["targets"] == uid
    (status,) = build_index(base, repo).statuses
    assert status.resolution == "none"


def test_refute_by_lineage_targets_displayed(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "refute", {"id": uid, "reason": "Wrong.", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["targets"] == uid


def test_search_auto_builds_and_renders_statuses(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    text, is_error = server.tool(
        "search", {"query": "bring", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert text.splitlines()[0] == "1 match(es) in 1 lineage(s)"
    assert "[current unverified flags: -]" in text.splitlines()[1]
    assert index_db_path(base, repo).is_file()


def test_search_symbol_finds_anchored_claims(server, code_repo, base):
    """The symbol fallback: exact identity, then a name fragment, no cppgraph."""
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    text, is_error = server.tool(
        "search", {"symbol": SYM_A, "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert text.splitlines()[0] == "1 match(es) in 1 lineage(s)"
    assert "[current unverified flags: -]" in text.splitlines()[1]
    assert text.splitlines()[-1].startswith("details: masora explain ")
    fragment, is_error = server.tool(
        "search", {"symbol": "Engine#start", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert fragment == text


def test_search_symbol_no_match_is_the_empty_shape(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    text, is_error = server.tool(
        "search",
        {
            "symbol": "scip-clang cxx . . nope#gone().",
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    assert text.endswith("no results")


def test_search_symbol_shared_by_several_lineages_yields_several_hits(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    server.tool(
        "note",
        note_args(repo, base, summary="Second lineage on the same symbol"),
    )
    text, is_error = server.tool(
        "search", {"symbol": SYM_A, "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert text.splitlines()[0] == "2 match(es) in 2 lineage(s)"


def test_search_symbol_schema_and_argument_gate(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    listing = server.request("tools/list")
    search = next(tool for tool in listing["result"]["tools"] if tool["name"] == "search")
    assert "symbol" in search["inputSchema"]["properties"]
    both, is_error = server.tool(
        "search",
        {"query": "bring", "symbol": SYM_A, "repo_root": str(repo), "base": str(base)},
    )
    assert is_error is True
    assert "mutually exclusive" in both
    neither, is_error = server.tool("search", {"repo_root": str(repo), "base": str(base)})
    assert is_error is True
    assert "is required" in neither


def test_search_surfaces_staleness_without_rebuilding(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    server.tool("search", {"query": "bring", "repo_root": str(repo), "base": str(base)})
    db = index_db_path(base, repo)
    before = db.stat().st_mtime_ns
    git(base, "add", "-A")
    git(base, "commit", "-m", "pending")
    text, is_error = server.tool(
        "search", {"query": "bring", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert "W-IDX-STALE" in text.splitlines()[0]
    assert "run masora index <base-dir> to rebuild now" in text.splitlines()[0]
    # the owner line names BOTH owners (the hook and the source-side rebuild)
    assert "the SessionStart hook and masora sync/gc own index rebuilds" in text.splitlines()[0]
    assert db.stat().st_mtime_ns == before


def test_search_freshness_axis_catches_uncommitted_note(server, code_repo, base):
    """The live-rollout freeze, end-to-end: note after index build → W-IDX-STALE names it."""
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    first, is_error = server.tool(
        "search", {"query": "bring", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert "W-IDX-STALE" not in first  # the build postdates the note

    server.tool("note", note_args(repo, base, summary="Second note about bring-up"))
    # deterministic freshness: push the new note's mtime past built_at + tolerance
    # (the real gap is milliseconds — the axis fires only ~2 s after the build)
    db = index_db_path(base, repo)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        (raw,) = conn.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
    finally:
        conn.close()
    built = datetime.fromisoformat(raw).timestamp()
    for path in base.rglob("*.claim.md"):
        os.utime(path, (built + 5, built + 5))
    text, is_error = server.tool(
        "search", {"query": "bring", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert "W-IDX-STALE" in text.splitlines()[0]
    assert "events written since the index build" in text.splitlines()[0]


def test_search_invalid_query_is_escaped_not_an_error(server, code_repo, base):
    """H3: a raw FTS-syntax query is escaped into a safe MATCH expression —
    a (possibly empty) result, never a tool error."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "search", {"query": "a AND (", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert "no results" in text


def test_mcp_search_star_enumerates(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    server.tool("note", note_args(repo, base, summary="Second note about bring-up"))
    text, is_error = server.tool(
        "search", {"query": "*", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert text.splitlines()[0] == "2 match(es) in 2 lineage(s)"
    assert "[current unverified flags: -]" in text
    assert "details: masora explain" in text


def test_list_stale_lists_non_current_lineages(server, code_repo, base, stub_bin):
    repo, head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    # the graph re-fingerprints the drifted working tree
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    text, is_error = server.tool("list_stale", {"repo_root": str(repo), "base": str(base)})
    assert is_error is False
    lines = text.splitlines()
    assert lines[0] == "re-check (1):"
    assert "[stale unverified flags: -]" in lines[1]
    assert "Bring-up order" in lines[1]
    assert "not applicable here" not in text


def test_list_stale_empty_base(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("list_stale", {"repo_root": str(repo), "base": str(base)})
    assert is_error is False
    assert text == "no stale lineages"


def test_list_stale_splits_recheck_from_not_applicable(server, code_repo, base, stub_bin):
    """§12.16(f)/(g): off-version lineages leave the re-check list for the
    separate 'not applicable here' list (true elsewhere, not actionable
    here); this line's own drift stays re-checkable."""
    repo, _head = code_repo
    server.ready()
    # lineage 1: established on a feature line main never took; main then
    # drops the symbol — the provable out_of_line fallback is off-version
    git(repo, "checkout", "-b", "feature")
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    git(repo, "add", "mongo/engine.cpp")
    git(repo, "commit", "-m", "feature")
    established = git(repo, "rev-parse", "HEAD")
    install_stub_graph(
        stub_bin,
        repo,
        established,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
    )
    note1, _ = server.tool("note", note_args(repo, base, anchors=[SYM_A]))
    lineage1 = note1.splitlines()[1].split()[1]
    git(repo, "checkout", "main")
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("void Engine::start() {\n    stop();\n    tick();\n}\n", ""),
        encoding="utf-8",
    )
    git(repo, "add", "mongo/engine.cpp")
    git(repo, "commit", "-m", "diverge")
    diverged = git(repo, "rev-parse", "HEAD")
    install_stub_graph(
        stub_bin,
        repo,
        diverged,
        {SYM_B: ("mongo/engine.cpp", 1, 2), SYM_C: ("mongo/engine.cpp", 3, 4)},
    )
    # lineage 2: established on main itself
    note2, _ = server.tool("note", note_args(repo, base, anchors=[SYM_B]))
    lineage2 = note2.splitlines()[1].split()[1]
    # then main's own drift: the anchored symbol's definition body changes
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("void Engine::start() {\n    stop();\n    tick();\n}\n", "").replace(
            "void Engine::stop() {\n}", "void Engine::stop() {\n    trace();\n}"
        ),
        encoding="utf-8",
    )
    git(repo, "add", "mongo/engine.cpp")
    git(repo, "commit", "-m", "drift")
    drift = git(repo, "rev-parse", "HEAD")
    install_stub_graph(
        stub_bin,
        repo,
        drift,
        {SYM_B: ("mongo/engine.cpp", 1, 3), SYM_C: ("mongo/engine.cpp", 4, 5)},
    )
    text, is_error = server.tool("list_stale", {"repo_root": str(repo), "base": str(base)})
    assert is_error is False
    lines = text.splitlines()
    assert lines[0] == "re-check (1):"
    assert lineage2 in lines[1]
    assert "[stale" in lines[1]
    assert "off-version" not in lines[1]
    assert lines[2] == "not applicable here (1):"
    assert lineage1 in lines[3]
    assert "off-version" in lines[3]


def test_search_any_version_mode_searches_active_versions(server, code_repo, base):
    """§12.16(f): default = the DISPLAYED version only; any_version = every
    ACTIVE version with its own context. The in_line v1 outranks the newer
    v2 (whose establishing commit is unknown to this checkout)."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    v1_id = note_text.splitlines()[1].split()[1]
    v1_rel = note_text.splitlines()[0].removeprefix("wrote ")
    v2_id = later_ulid(v1_id)
    write_v2(base, v1_rel, v2_id)
    # default: a hit on the non-displayed active v2 does not surface
    text, is_error = server.tool(
        "search", {"query": "Second", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert text == "no results"
    # the displayed v1 carries its own context on its line; promoting the
    # unprovable v2 could change the display — the degraded ordering renders
    # once, on the lineage header
    text, _ = server.tool("search", {"query": "Bring", "repo_root": str(repo), "base": str(base)})
    lines = text.splitlines()
    assert "[context: degraded]" in lines[1]
    assert f"  {v1_id} Bring-up order: start before stop [established: in_line]" in lines[2]
    assert "[context: degraded]" not in lines[2]
    # any_version: the hit version's identity, its own context alongside
    text, _ = server.tool(
        "search",
        {"query": "Second", "any_version": True, "repo_root": str(repo), "base": str(base)},
    )
    assert f"  {v2_id} Second version" in text
    assert "details: masora explain" in text


def test_search_any_version_never_returns_refuted_versions(server, code_repo, base):
    """Refuted archaeology is not searched (§12.16(h)) — a future history
    tool owns it; the none lineage's newest stays findable by default."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    server.tool(
        "refute",
        {"id": uid, "reason": "Provably wrong.", "repo_root": str(repo), "base": str(base)},
    )
    text, is_error = server.tool(
        "search", {"query": "Bring", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert uid in text  # negative knowledge: the none lineage's newest
    text, _ = server.tool(
        "search", {"query": "Bring", "any_version": True, "repo_root": str(repo), "base": str(base)}
    )
    assert text == "no results"


def test_search_schema_records_the_refuted_exclusion(server):
    server.ready()
    listing = server.request("tools/list")
    tools = {tool["name"]: tool for tool in listing["result"]["tools"]}
    prop = tools["search"]["inputSchema"]["properties"]["any_version"]
    assert prop["type"] == "boolean"
    assert "Refuted versions are never searched" in prop["description"]


def test_write_tools_require_repo_root(server, code_repo, base):
    _repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "note",
        {
            "statement": "s",
            "summary": "s",
            "base": str(base),
        },
    )
    assert is_error is True
    assert "E-MCP-ARGS" in text and "repo_root" in text


def test_verify_by_lineage_targets_displayed_version_at_v2(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    v1_rel = note_text.splitlines()[0].removeprefix("wrote ")
    v2_id = later_ulid(uid)
    write_v2(base, v1_rel, v2_id)
    text, is_error = server.tool(
        "verify",
        {"id": uid, "evidence": ["re-checked v2"], "repo_root": str(repo), "base": str(base)},
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["targets"] == v2_id
    assert data["targets"] != uid


def test_refute_by_lineage_targets_displayed_version_at_v2(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    v1_rel = note_text.splitlines()[0].removeprefix("wrote ")
    v2_id = later_ulid(uid)
    write_v2(base, v1_rel, v2_id)
    text, is_error = server.tool(
        "refute",
        {
            "id": uid,
            "reason": "Displayed version is wrong.",
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    assert "doubt" not in text
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["targets"] == v2_id
    assert data["targets"] != uid


def test_note_statement_round_trips_control_characters(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    statement = 'line one\n---\nline "three"\ttab'
    text, is_error = server.tool(
        "note", note_args(repo, base, statement=statement, anchors=[SYM_A])
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    raw = (base / rel).read_text(encoding="utf-8")
    assert raw.count("---\n") == 2
    data = load_frontmatter(raw, rel)
    assert data["statement"] == statement
    assert data["summary"] == "Bring-up order: start before stop"
    assert check_base(base).errors == []


def test_rapid_consecutive_notes_monotonic_ulids(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    ids = []
    for _ in range(5):
        text, is_error = server.tool("note", note_args(repo, base))
        assert is_error is False
        ids.append(text.splitlines()[1].split()[1])
    assert len(set(ids)) == len(ids)
    assert all(a < b for a, b in pairwise(ids))
    assert check_base(base).errors == []


def test_server_exit_code_zero_on_eof(server):
    server.ready()
    code, _stderr = server.finish()
    assert code == 0


# --- credential guard in the shared write path (E-WRITE-SECRET) ---

UNANCHORED = {"anchors": None, "unanchored": True, "unanchored_reason": "no anchor applies"}

PEM_BLOCK = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA7nHzOFytcqT0\n-----END RSA PRIVATE KEY-----"
)

SECRET_STATEMENTS = {
    "pem": PEM_BLOCK,
    "aws": "the client id is AKIAI44QH8DHBEXAMPLE in staging",
    "ghp": "the leaked token was ghp_Az09BcdEfGhIjKlMnOpQrStUvWxz",
    "github_pat": "token github_pat_Az09BcdEfGhIjKlMnOpQrStUvWx123",
    "sk": "key sk-az3BcDeFgHiJkLmNoPqRsTuVwXy012345",
    "xoxb": "bot token xoxb-123456789012-ABCDEFabcdef",
    "assigned": "the config had password=Ht7#kLm2Qx9Zr4Vb8Nc1 written in it",
}


@pytest.mark.parametrize("family", sorted(SECRET_STATEMENTS))
def test_note_refuses_credential_shapes_per_family(server, code_repo, base, family):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "note", note_args(repo, base, statement=SECRET_STATEMENTS[family], **UNANCHORED)
    )
    assert is_error is True, family
    assert "E-WRITE-SECRET" in text, family
    assert "nothing is written" in text, family
    assert not list(base.rglob("*.md")), family


def test_verify_refuses_secret_in_evidence(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base, **UNANCHORED))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["reviewed the auth flow", SECRET_STATEMENTS["ghp"]],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is True
    assert "E-WRITE-SECRET" in text and "evidence" in text
    assert not list(base.rglob("*.verify.md"))


def test_doubt_refuses_secret_in_reason(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base, **UNANCHORED))
    uid = note_text.splitlines()[1].split()[1]
    server.tool(
        "verify", {"id": uid, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)}
    )
    text, is_error = server.tool(
        "doubt",
        {
            "id": uid,
            "reason": SECRET_STATEMENTS["assigned"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is True
    assert "E-WRITE-SECRET" in text
    assert not list(base.rglob("*.doubt.md"))


@pytest.mark.parametrize(
    "statement",
    [
        "we hash the password field with bcrypt before storage",
        "the login form has a password field and a token bucket rate limiter",
        "auth uses JWT; set password=abc123 in the test fixture",  # short/single-class value
        "the service reads api_key from process.env at startup",
        "token bucket refills at 10 requests per second",
    ],
)
def test_note_accepts_password_discussion_lookalikes(server, code_repo, base, statement):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, statement=statement, **UNANCHORED))
    assert is_error is False, text
    rel = text.splitlines()[0].removeprefix("wrote ")
    assert (base / rel).is_file()
    assert check_base(base).errors == []


def test_write_and_check_refuses_secret_in_summary_directly(tmp_path):
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    (base_dir / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    data = make_claim("01J8Z3K0000000000000000000", summary=SECRET_STATEMENTS["aws"])
    with pytest.raises(WriteError) as exc:
        write_and_check(base_dir, data)
    assert exc.value.code == "E-WRITE-SECRET"
    assert not list(base_dir.rglob("*.md"))


def test_note_accepts_questions_and_persists_them(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    questions = [
        "What is the bring-up order for the stream components?",
        "Which side start() and stop() race on?",
    ]
    text, is_error = server.tool("note", note_args(repo, base, questions=questions))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    content = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert content["questions"] == questions


def test_note_questions_violations_refused(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, questions=[]))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    content = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert "questions" not in content
    text, is_error = server.tool(
        "note", note_args(repo, base, questions=[f"Question {i}?" for i in range(6)])
    )
    assert is_error is True
    assert "E-QUESTIONS" in text
    text, is_error = server.tool(
        "note", note_args(repo, base, questions=["Same question?", "Same question?"])
    )
    assert is_error is True
    assert "E-QUESTIONS" in text


def test_write_and_check_refuses_secret_in_a_question(tmp_path):
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    (base_dir / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    data = make_claim(
        "01J8Z3K0000000000000000000",
        questions=[f"How is {SECRET_STATEMENTS['aws']} validated?"],
    )
    with pytest.raises(WriteError) as exc:
        write_and_check(base_dir, data)
    assert exc.value.code == "E-WRITE-SECRET"
    assert not list(base_dir.rglob("*.md"))


def test_explain_tool_tells_the_whole_story(server, code_repo, tmp_path):
    repo, _head = code_repo
    base = tmp_path / "story"
    base.mkdir()
    (base / "base.toml").write_text('name = "b"\ncode_remotes = []\n', encoding="utf-8")
    write_event(base, "2026-09/x/01J8Z3K0000000000000000000.claim.md", make_claim(ULID_L1))
    write_event(
        base,
        "2026-09/x/01J8Z3K0000000000000000001.verify.md",
        make_verify("01J8Z3K0000000000000000001", ULID_L1, ULID_L1, evidence=["replay: 3 edges"]),
    )
    server.ready()

    text, is_error = server.tool(
        "explain", {"lineage": ULID_L1, "repo_root": str(repo), "base": str(base)}
    )

    assert is_error is False
    assert f"lineage {ULID_L1}" in text
    assert "verified(llm)" in text
    assert "displayed version: 01J8Z3K0000000000000000000" in text
    assert "01J8Z3K0000000000000000001 verify (llm) — verified: One line summary" in text
    assert "active verify evidence (01J8Z3K0000000000000000001):" in text
    assert "- replay: 3 edges" in text


def test_explain_tool_unknown_lineage_is_a_clean_error(server, code_repo, base):
    repo, _head = code_repo
    server.ready()

    text, is_error = server.tool(
        "explain",
        {"lineage": "01J8Z3K0000000000000000009", "repo_root": str(repo), "base": str(base)},
    )

    assert is_error is True
    assert "E-EXPLAIN-UNKNOWN" in text


def tmp_story_base(base: Path) -> Path:
    """A small story base (one lineage: founder claim + active verify)."""
    story = base.parent / "history-story"
    story.mkdir()
    (story / "base.toml").write_text('name = "b"\ncode_remotes = []\n', encoding="utf-8")
    write_event(story, "2026-09/x/01J8Z3K0000000000000000000.claim.md", make_claim(ULID_L1))
    write_event(
        story,
        "2026-09/x/01J8Z3K0000000000000000001.verify.md",
        make_verify("01J8Z3K0000000000000000001", ULID_L1, ULID_L1, evidence=["replay: 3 edges"]),
    )
    return story


V2_ID = "01J8Z3K0000000000000000005"


def test_history_tool_renders_the_exhaustive_chain(server, code_repo, base):
    """The exhaustive sibling: every event renders — the refuted content
    explain hides stays visible here, with per-event activity treatment."""
    repo, _head = code_repo
    story = tmp_story_base(base)
    write_event(
        story,
        "2026-09/x/01J8Z3K0000000000000000005.claim.md",
        make_claim(V2_ID, lineage=ULID_L1, reason="v2"),
    )
    write_event(
        story,
        "2026-09/x/01J8Z3K0000000000000000007.refute.md",
        make_doubt("01J8Z3K0000000000000000007", ULID_L1, V2_ID, kind="refute", reason="Wrong."),
    )
    server.ready()

    text, is_error = server.tool(
        "history", {"id": ULID_L1, "repo_root": str(repo), "base": str(story)}
    )

    assert is_error is False
    assert f"history {ULID_L1} (4 events, oldest first):" in text
    assert f"  {V2_ID} claim" in text
    assert "activity: refuted by 01J8Z3K0000000000000000007" in text
    assert "  folded status:" in text
    assert f"displayed version: {ULID_L1}" in text
    # provider-free: no graph was opened for the render
    assert "anchors: 1 (not evaluated — history is provider-free)" in text


def test_history_tool_unknown_id_is_a_clean_error(server, code_repo, base):
    repo, _head = code_repo
    server.ready()

    text, is_error = server.tool(
        "history", {"id": "01J8Z3K0000000000000000009", "repo_root": str(repo), "base": str(base)}
    )

    assert is_error is True
    assert "E-HISTORY-UNKNOWN" in text


def test_history_tool_ambiguous_prefix_lists_candidates(server, code_repo, base):
    repo, _head = code_repo
    story = tmp_story_base(base)
    write_event(
        story,
        "2026-09/y/01J8Z3K000000000000000000A.claim.md",
        make_claim("01J8Z3K000000000000000000A"),
    )
    server.ready()

    text, is_error = server.tool(
        "history", {"id": "01J8Z3K00000000000000000", "repo_root": str(repo), "base": str(story)}
    )

    assert is_error is True
    assert "E-HISTORY-UNKNOWN" in text
    assert ULID_L1 in text and "01J8Z3K000000000000000000A" in text


def test_history_tool_needs_no_repo(server, code_repo, base):
    """history is provider-free: base resolution alone is enough (the id
    parameter names the lineage; no graph store is ever consulted)."""
    story = tmp_story_base(base)
    server.ready()

    text, is_error = server.tool("history", {"id": ULID_L1, "base": str(story)})

    assert is_error is False
    assert f"history {ULID_L1}" in text


def test_explain_tool_and_cli_output_agree(server, code_repo, tmp_path, capsys):
    repo, _head = code_repo
    base = tmp_path / "story"
    base.mkdir()
    (base / "base.toml").write_text('name = "b"\ncode_remotes = []\n', encoding="utf-8")
    write_event(base, "2026-09/x/01J8Z3K0000000000000000000.claim.md", make_claim(ULID_L1))
    write_event(
        base,
        "2026-09/x/01J8Z3K0000000000000000001.verify.md",
        make_verify("01J8Z3K0000000000000000001", ULID_L1, ULID_L1, evidence=["replay: 3 edges"]),
    )
    server.ready()
    mcp_text, is_error = server.tool(
        "explain", {"lineage": ULID_L1, "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False

    assert main(["explain", str(base), ULID_L1, "--repo", str(repo)]) == 0
    cli_block = capsys.readouterr().out.split("\n", 1)[1]

    assert mcp_text.strip() == cli_block.strip()


def test_note_accepts_keywords_and_persists_them(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    keywords = ["CSFLE", "change stream", "KeyRotation"]
    text, is_error = server.tool("note", note_args(repo, base, keywords=keywords))
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    content = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert content["keywords"] == keywords


def test_note_keywords_violations_refused(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "note", note_args(repo, base, keywords=[f"term {i}" for i in range(11)])
    )
    assert is_error is True
    assert "E-KEYWORDS" in text
    text, is_error = server.tool("note", note_args(repo, base, keywords=["same-term", "same-term"]))
    assert is_error is True
    assert "E-KEYWORDS" in text


def test_write_and_check_refuses_secret_in_a_keyword(tmp_path):
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    (base_dir / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    data = make_claim(
        "01J8Z3K0000000000000000000",
        keywords=[f"{SECRET_STATEMENTS['aws']} rotation"],
    )
    with pytest.raises(WriteError) as exc:
        write_and_check(base_dir, data)
    assert exc.value.code == "E-WRITE-SECRET"
    assert not list(base_dir.rglob("*.md"))


def test_search_render_ends_with_the_details_line(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, keywords=["KeyRotation"]))
    assert is_error is False
    text, is_error = server.tool(
        "search", {"query": "KeyRotation", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert "matched keyword: KeyRotation" in text
    lineage_id = text.splitlines()[1].split()[0]
    assert f"details: masora explain {lineage_id}" in text


def test_verify_on_structural_claim_states_proof_not_replayed(server, code_repo, base):
    """H1 honesty step: the proof_query is NEVER executed by the verify tool —
    the event and the output say so explicitly."""
    repo, _head = code_repo
    server.ready()
    proof_query = {
        "tool": "cppgraph.calls",
        "args": {"symbol": SYM_A},
        "expect": {"op": "count", "value": 2},
        "provider_version": "0.4.5",
    }
    text, is_error = server.tool(
        "note", note_args(repo, base, **{"class": "structural", "proof_query": proof_query})
    )
    assert is_error is False, text
    uid = text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {
            "id": uid,
            "evidence": ["replay: 2 edges, expected 2"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False, text
    assert "proof not replayed" in text
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert any(item.startswith("proof not replayed") for item in data["evidence"])


def test_refute_human_source_is_refused_from_mcp(server, code_repo, base):
    """H4: refutations carry the trust label too — human is a local CLI act."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "refute",
        {
            "id": uid,
            "reason": "contradicted by the code",
            "repo_root": str(repo),
            "base": str(base),
            "source": "human",
        },
    )
    assert is_error is True
    assert "E-MCP-HUMAN" in text
    assert not list(base.rglob("*.refute.md"))


# --- Phase 4: MCP index reuse without repo_root; stdio UTF-8 ------------------


def test_search_without_repo_root_reuses_the_code_repo_index(server, code_repo, base, home):
    """LOW: a search/list_stale call that omits repo_root must reuse the
    index keyed by the code repo (one probe budget), never build a duplicate
    base-keyed index alongside it."""
    repo, _head = code_repo
    server.ready()
    _note_text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False
    text, is_error = server.tool(
        "search", {"query": "start", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert "match" in text
    dbs = list(home.rglob("*.db"))
    assert len(dbs) == 1

    text, is_error = server.tool("search", {"query": "start", "base": str(base)})
    assert is_error is False
    assert "1 match" in text or "match(es)" in text
    # No duplicate index was built for the base-dir key.
    assert list(home.rglob("*.db")) == dbs

    text, is_error = server.tool("list_stale", {"base": str(base)})
    assert is_error is False
    assert list(home.rglob("*.db")) == dbs


def test_stdio_streams_reconfigured_to_utf8(monkeypatch):
    """LOW: the stdio server is locale-independent — stdin/stdout are
    reconfigured to UTF-8 when they support it."""
    import io

    from masora import mcp

    class FakeIn(io.StringIO):
        encoding = "ascii"

        def __init__(self):
            super().__init__(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "notifications/initialized"})
                + "\n"
            )
            self.reconfigured = None

        def reconfigure(self, **kwargs):
            self.reconfigured = kwargs

    class FakeOut(FakeIn):
        def __init__(self):
            super().__init__()
            self.lines = []

        def write(self, text):
            self.lines.append(text)

        def flush(self):
            pass

    fake_in, fake_out = FakeIn(), FakeOut()
    monkeypatch.setattr(mcp.sys, "stdin", fake_in)
    monkeypatch.setattr(mcp.sys, "stdout", fake_out)
    assert mcp.serve() == 0
    assert fake_in.reconfigured == {"encoding": "utf-8"}
    assert fake_out.reconfigured == {"encoding": "utf-8"}


# --- the unrefute tool (the inverse move of refute, FORMAT.md §5.4) -----------


def refute_args(refute_id: str, repo: Path, base_dir: Path, **overrides) -> dict:
    args = {
        "id": refute_id,
        "reason": "The replay no longer contradicts the claim.",
        "repo_root": str(repo),
        "base": str(base_dir),
    }
    args.update(overrides)
    return args


def test_unrefute_round_trip_through_index(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    refute_text, _ = server.tool(
        "refute", {"id": uid, "reason": "Wrong.", "repo_root": str(repo), "base": str(base)}
    )
    refute_id = refute_text.splitlines()[1].split()[1]
    text, is_error = server.tool("unrefute", refute_args(refute_id, repo, base))
    assert is_error is False
    lines = text.splitlines()
    rel = lines[0].removeprefix("wrote ")
    unrefute_id = lines[1].split()[1]
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "unrefute"
    assert data["targets"] == refute_id
    assert data["source"] == "llm"
    assert data["reason"]
    assert rel.endswith(f"{unrefute_id}.unrefute.md")
    assert (
        rel.rsplit("/", 1)[0]
        == refute_text.splitlines()[0].removeprefix("wrote ").rsplit("/", 1)[0]
    )
    # the refuted version is a display candidate again
    (status,) = build_index(base, repo).statuses
    assert status.resolution == "current"
    assert status.displayed == uid
    assert check_base(base).errors == []


def test_unrefute_carries_reason_evidence_and_provenance(server, code_repo, base):
    repo, head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    refute_text, _ = server.tool(
        "refute", {"id": uid, "reason": "Wrong.", "repo_root": str(repo), "base": str(base)}
    )
    refute_id = refute_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "unrefute",
        refute_args(
            refute_id,
            repo,
            base,
            evidence=["cppgraph .calls replay: 2 of 2 edges"],
            name="glm-5p3-flash",
            effort="high",
        ),
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["evidence"] == ["cppgraph .calls replay: 2 of 2 edges"]
    assert data["name"] == "glm-5p3-flash" and data["effort"] == "high"
    assert data["recorded_at"] == {"commit": head, "graph_commit": head}


def test_unrefute_human_source_is_refused_from_mcp(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    refute_text, _ = server.tool(
        "refute", {"id": uid, "reason": "Wrong.", "repo_root": str(repo), "base": str(base)}
    )
    refute_id = refute_text.splitlines()[1].split()[1]
    text, is_error = server.tool("unrefute", refute_args(refute_id, repo, base, source="human"))
    assert is_error is True
    assert "E-MCP-HUMAN" in text
    assert not list(base.rglob("*.unrefute.md"))


def test_unrefute_requires_a_refute_id(server, code_repo, base):
    """A claim/verify/doubt id is an E-MCP-ARGS refusal; a lineage has NO
    lineage form (the same rule as undoubt) — an unrefute on a never-refuted
    lineage fails with the tool's own diagnostic, nothing written."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    for target in (uid, uid):  # claim id and lineage id (a founder: they coincide)
        text, is_error = server.tool("unrefute", refute_args(target, repo, base))
        assert is_error is True
        assert "E-MCP-ARGS" in text and "refute" in text
    server.tool(
        "verify", {"id": uid, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)}
    )
    verify_text, _ = server.tool(
        "verify", {"id": uid, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)}
    )
    verify_id = verify_text.splitlines()[1].split()[1]
    text, is_error = server.tool("unrefute", refute_args(verify_id, repo, base))
    assert is_error is True
    assert "E-MCP-ARGS" in text and "refute" in text
    assert not list(base.rglob("*.unrefute.md"))


def test_unrefute_unknown_id(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("unrefute", refute_args("01J8Z3K0000000000000000009", repo, base))
    assert is_error is True
    assert "E-MCP-UNKNOWN-ID" in text


def test_unrefute_post_check_failure_writes_nothing(server, code_repo, base, monkeypatch, tmp_path):
    """Atomicity: a failing post-write check unlinks the just-written file —
    the tool never returns success on an invalid tree (FORMAT.md §6)."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    refute_text, _ = server.tool(
        "refute", {"id": uid, "reason": "Wrong.", "repo_root": str(repo), "base": str(base)}
    )
    refute_id = refute_text.splitlines()[1].split()[1]
    existing = list(base.rglob("*.md"))
    # Force a duplicate id: the post-check must refuse and unlink (E-DUP-ID).
    import masora.mcp as mcp_module

    monkeypatch.setattr(mcp_module, "new_ulid", lambda: refute_id)
    with pytest.raises(WriteError) as exc:
        mcp_module._tool_unrefute(refute_args(refute_id, repo, base))
    assert exc.value.code == "E-DUP-ID"
    assert list(base.rglob("*.md")) == existing
    assert not list(base.rglob("*.tmp"))


def structural_note_args(repo: Path, base_dir: Path | None, **overrides) -> dict:
    args = note_args(
        repo,
        base_dir,
        summary="Engine::start calls stop and tick",
        anchors=[SYM_A],
        **{"class": "structural"},
        **overrides,
    )
    return args


def make_proof_query(
    symbol: str = SYM_A, op: str = "set-equality", value=None, tool: str = "cppgraph.what_it_calls"
) -> dict:
    return {
        "tool": tool,
        "args": {"symbol": symbol},
        "expect": {
            "op": op,
            "value": [SYM_B, SYM_C] if value is None else value,
        },
        "provider_version": "cppgraph 0.1.0",
    }


def test_verify_structural_target_replays_proof_and_records_replay_evidence(
    server, code_repo, base
):
    """A matching graph: the verify proceeds, the evidence records the
    replay line, and the 'proof not replayed' qualifier is gone."""
    repo, head = code_repo
    server.ready()
    note_text, is_error = server.tool(
        "note", structural_note_args(repo, base, proof_query=make_proof_query())
    )
    assert is_error is False
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify", {"id": uid, "evidence": ["x"], "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert f"replay cppgraph.what_it_calls {head}: match (2 symbols)" in data["evidence"]
    assert not any("proof not replayed" in line for line in data["evidence"])
    assert "proof replayed:" in text
    assert check_base(base).errors == []


def test_verify_structural_replay_mismatch_refuses_and_writes_nothing(server, code_repo, base):
    """Definitive mismatch → E-MCP-REPLAY hard refusal with the diff; the
    verify event is never written (FORMAT.md §6 atomicity)."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool(
        "note",
        structural_note_args(
            repo,
            base,
            proof_query=make_proof_query(value=[SYM_B]),  # the graph has 2 callees
        ),
    )
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify", {"id": uid, "evidence": ["x"], "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-REPLAY" in text and "mismatch" in text
    assert str([SYM_B]) in text  # the expected-vs-got diff is in the refusal
    assert not list(base.rglob("*.verify.md"))


def test_verify_structural_unsupported_tool_keeps_honest_two_step(server, code_repo, base):
    """A registered-prefix tool outside the v1 replay whitelist (e.g. a legacy
    `cppgraph.calls` proof_query) NEVER refuses — the verify proceeds with the
    explicit 'proof not replayed' evidence line."""
    repo, _head = code_repo
    server.ready()
    note_text, is_error = server.tool(
        "note",
        structural_note_args(repo, base, proof_query=make_proof_query(tool="cppgraph.calls")),
    )
    assert is_error is False
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify", {"id": uid, "evidence": ["x"], "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert any("proof not replayed" in line for line in data["evidence"])
    assert not any("replay cppgraph" in line for line in data["evidence"])
    assert "proof not replayed" in text
    assert check_base(base).errors == []


def test_replay_proof_unavailable_registry_takes_the_two_step_branch():
    """`unavailable` never refuses: `_replay_proof` returns no evidence and no
    refusal, so the verify proceeds with the 'proof not replayed' line. A
    server-level drill is impossible by construction — an unanchored
    structural claim is schema-rejected (E-ANCHOR), and an anchored one needs
    the graph for fingerprints first (E-GRAPH-ABSENT here, no store)."""
    from masora import cppgraph
    from masora.mcp import _replay_proof

    registry = cppgraph.cppgraph_registry(Path("/nowhere"), no_cppgraph=False)
    assert registry.available is False
    outcome, evidence, refusal = _replay_proof(registry, make_proof_query())
    assert outcome == "unavailable"
    assert evidence is None and refusal is None


def test_verify_semantic_target_is_never_replayed(server, code_repo, base):
    """Semantic targets: unchanged — no replay, no refusal, no two-step line."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "verify",
        {"id": uid, "evidence": ["I read the code"], "repo_root": str(repo), "base": str(base)},
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["evidence"] == ["I read the code"]
    assert "proof" not in text


# --- recheck (DESIGN-replay-recheck-same-as.md §3.2, wave 4) ---


def _structural_claim(server, repo, base, **overrides):
    """A structural claim written via the note tool; returns the claim ULID."""
    overrides.setdefault("proof_query", make_proof_query())
    note_text, is_error = server.tool("note", structural_note_args(repo, base, **overrides))
    assert is_error is False
    return note_text.splitlines()[1].split()[1]


def test_recheck_structural_match_appends_verify_with_replay_evidence(server, code_repo, base):
    """Structural match: recheck appends ONE verify carrying the replay
    evidence line and fresh snapshots — the mechanical collection + the
    agent's verdict, via the existing write path."""
    repo, head = code_repo
    server.ready()
    uid = _structural_claim(server, repo, base)
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "verify",
            "reason": "Re-checked after the reindex.",
            "evidence": ["I re-read the callers"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "verify" and data["targets"] == uid
    assert f"replay cppgraph.what_it_calls {head}: match (2 symbols)" in data["evidence"]
    assert "I re-read the callers" in data["evidence"]
    assert "Re-checked after the reindex." in data["evidence"]
    assert SYM_A in data["snapshots"]
    assert "proof replayed:" in text
    assert check_base(base).errors == []


def test_recheck_structural_mismatch_refuses_verify_and_writes_nothing(server, code_repo, base):
    """Definitive replay mismatch → the verify verdict is refused
    (E-MCP-REPLAY), nothing written; the doubt verdict still works."""
    repo, _head = code_repo
    server.ready()
    uid = _structural_claim(
        server,
        repo,
        base,
        proof_query=make_proof_query(value=[SYM_B]),  # the graph has 2 callees
    )
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "verify",
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is True
    assert "E-MCP-REPLAY" in text and "mismatch" in text
    assert not list(base.rglob("*.verify.md")) and not list(base.rglob("*.doubt.md"))


def test_recheck_drift_refuses_both_verdicts_and_writes_nothing(server, code_repo, base, stub_bin):
    """Fingerprint drift → E-MCP-DRIFT for BOTH verdicts, nothing written
    (owner decision §6.3: the agent decides doubt vs a new claim version
    with the diff in hand, never an auto-doubt)."""
    repo, head = code_repo
    server.ready()
    uid = _structural_claim(server, repo, base)
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    # the graph re-fingerprints the drifted working tree
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    for verdict in ("verify", "doubt"):
        args = {
            "id": uid,
            "verdict": verdict,
            "repo_root": str(repo),
            "base": str(base),
        }
        if verdict == "doubt":
            args["reason"] = "maybe wrong"
        text, is_error = server.tool("recheck", args)
        assert is_error is True, text
        assert "E-MCP-DRIFT" in text
    assert not list(base.rglob("*.verify.md")) and not list(base.rglob("*.doubt.md"))


def test_recheck_unsupported_tool_both_verdicts_take_the_two_step(server, code_repo, base):
    """Provider cannot evaluate the recorded tool (legacy `cppgraph.calls`):
    BOTH verdicts proceed — never a refusal — with the explicit
    'proof not replayed' evidence line on the verify."""
    repo, _head = code_repo
    server.ready()
    uid = _structural_claim(server, repo, base, proof_query=make_proof_query(tool="cppgraph.calls"))
    text, is_error = server.tool(
        "recheck", {"id": uid, "verdict": "verify", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert any("proof not replayed" in line for line in data["evidence"])
    assert not any("replay cppgraph" in line for line in data["evidence"])
    verify_id = text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "doubt",
            "reason": "Cautious re-check.",
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "doubt" and data["targets"] == verify_id


def test_recheck_not_found_refuses_verify_and_writes_nothing(server, code_repo, base, stub_bin):
    """`not_found` is a DEFINITIVE replay failure (the queried symbol is not
    in the graph): the verify verdict is refused with E-MCP-REPLAY, nothing
    written; the doubt verdict still proceeds (the cautious direction is
    always honest)."""
    repo, head = code_repo
    server.ready()
    uid = _structural_claim(
        server, repo, base, proof_query=make_proof_query(symbol=SYM_B, value=[])
    )
    # the proof replays while SYM_B exists (what_it_calls(SYM_B) = {}): the
    # verify a later doubt targets is recorded first
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "verify",
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    verify_id = text.splitlines()[1].split()[1]
    # a re-index dropped SYM_B from the graph — the proof now misses
    # definitively (a schema:1 miss document, exit 1)
    install_stub_graph(stub_bin, repo, head, {SYM_A: ("mongo/engine.cpp", 1, 4)}, [])
    text, is_error = server.tool(
        "recheck", {"id": uid, "verdict": "verify", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-REPLAY" in text and "not_found" in text
    assert len(list(base.rglob("*.verify.md"))) == 1  # only the pre-existing one
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "doubt",
            "reason": "The recorded symbol is gone.",
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "doubt" and data["targets"] == verify_id
    assert any("not_found" in line for line in data["evidence"])


def test_recheck_unavailable_provider_both_verdicts_take_the_two_step(
    server, code_repo, base, monkeypatch
):
    """Provider unavailable → BOTH verdicts proceed via the honest two-step,
    never a refusal — same rule as verify. Server-level drilling is
    impossible by construction (an unanchored structural claim is
    schema-rejected, and an anchored one needs the graph for fingerprints
    first, E-GRAPH-ABSENT), so the tool function is invoked in-process over a
    stub registry whose fingerprints still serve the claim's anchors while
    the replay itself reports `unavailable` (the found-but-stale store
    case)."""
    from masora import cppgraph
    from masora.mcp import _tool_recheck

    repo, _head = code_repo

    class UnavailableReplayRegistry:
        """Fingerprints/edges serve the claim; replay reports `unavailable`."""

        available = True

        def __init__(self, claim):
            self._claim = claim

        @property
        def graph_commit(self):
            return "0" * 40

        def fingerprints(self, _provider, identity):
            return next(a.fingerprint for a in self._claim.anchors if a.identity == identity)

        def edges(self, _provider, identity):
            return next(a.snapshot for a in self._claim.anchors if a.identity == identity)

        def replay(self, _tool, _args, _expect):
            return cppgraph.ReplayResult("unavailable")

        def close(self):
            pass

    # an anchored structural claim whose proof would replay if the provider
    # could evaluate it
    note_text, is_error = server.tool(
        "note", structural_note_args(repo, base, proof_query=make_proof_query())
    )
    assert is_error is False
    uid = note_text.splitlines()[1].split()[1]
    claim = records(base)[uid]

    real_registry = cppgraph.cppgraph_registry
    monkeypatch.setattr(
        cppgraph, "cppgraph_registry", lambda _repo: UnavailableReplayRegistry(claim)
    )

    text = _tool_recheck(
        {
            "id": uid,
            "verdict": "verify",
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
        }
    )
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "verify"
    assert any("proof not replayed" in line for line in data["evidence"])
    assert not any("replay cppgraph" in line for line in data["evidence"])

    text = _tool_recheck(
        {
            "id": uid,
            "verdict": "doubt",
            "reason": "Cautious re-check.",
            "repo_root": str(repo),
            "base": str(base),
        }
    )
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "doubt"
    assert any("proof not replayed" in line for line in data["evidence"])
    monkeypatch.setattr(cppgraph, "cppgraph_registry", real_registry)


def test_recheck_semantic_claim_no_replay(server, code_repo, base):
    """Semantic target: no replay, no two-step line, no refusal — the normal
    verify/doubt path with fresh fingerprints pre-collected."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    uid = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "verify",
            "evidence": ["I read the code"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["evidence"] == ["I read the code"]
    assert "proof" not in text
    assert SYM_A in data["snapshots"]
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "doubt",
            "reason": "I now disagree.",
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["kind"] == "doubt"
    assert "evidence" not in data  # no mechanical lines for a semantic target


def test_recheck_unknown_and_ambiguous_ids_use_the_history_codes(server, code_repo, base):
    """Unknown id / ambiguous prefix → E-HISTORY-UNKNOWN (the history/explain
    precedent codes), nothing written."""
    repo, _head = code_repo
    server.ready()
    _structural_claim(server, repo, base)
    # two fixed-ULID UNANCHORED lineages sharing a long prefix, for the
    # ambiguous case — unanchored so the resolution sanity recheck below is
    # a pure id-resolution exercise (no graph evidence to refuse)
    unanchored = {
        "anchors": [],
        "unanchored": True,
        "unanchored_reason": "fixture claim, no anchors",
    }
    write_event(
        base,
        "2026-09/y/01J8Z3K000000000000000000A.claim.md",
        make_claim("01J8Z3K000000000000000000A", **unanchored),
    )
    write_event(
        base,
        "2026-09/z/01J8Z3K000000000000000000B.claim.md",
        make_claim("01J8Z3K000000000000000000B", **unanchored),
    )
    for bad in (
        "01J8Z3K0000000000000000009",  # unknown
        "01J8Z3K000000000000000000",  # ambiguous prefix of the two claims above
    ):
        text, is_error = server.tool(
            "recheck",
            {
                "id": bad,
                "verdict": "verify",
                "evidence": ["x"],
                "repo_root": str(repo),
                "base": str(base),
            },
        )
        assert is_error is True
        assert "E-HISTORY-UNKNOWN" in text
    # sanity: a unique prefix still resolves (and writes — cleaned by the
    # tmp base teardown); nothing above wrote anything
    text, is_error = server.tool(
        "recheck",
        {
            "id": "01J8Z3K000000000000000000A",
            "verdict": "verify",
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert is_error is False
    assert not list(base.rglob("*.doubt.md"))


def test_recheck_doubt_without_reason_is_an_arg_error(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    uid = _structural_claim(server, repo, base)
    text, is_error = server.tool(
        "recheck", {"id": uid, "verdict": "doubt", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-ARGS" in text and "reason" in text


def test_recheck_human_source_refused(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    uid = _structural_claim(server, repo, base)
    text, is_error = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "verify",
            "evidence": ["x"],
            "repo_root": str(repo),
            "base": str(base),
            "source": "human",
        },
    )
    assert is_error is True
    assert "E-MCP-HUMAN" in text


def test_recheck_cli_parity_with_the_mcp_tool(
    server, code_repo, base, stub_bin, monkeypatch, capsys
):
    """`masora recheck` is a thin wrapper over the same core as the MCP tool:
    same event bytes, same output shape; a refusal exits 1 and writes nothing."""
    repo, head = code_repo
    server.ready()
    uid = _structural_claim(server, repo, base)
    mcp_text, _ = server.tool(
        "recheck",
        {
            "id": uid,
            "verdict": "verify",
            "evidence": ["cli parity"],
            "repo_root": str(repo),
            "base": str(base),
        },
    )
    assert "proof replayed:" in mcp_text
    code = main(
        [
            "recheck",
            str(base),
            uid,
            "--verdict",
            "verify",
            "--evidence",
            "cli parity",
            "--repo",
            str(repo),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    rel = out.splitlines()[1].removeprefix("wrote ")
    assert rel.endswith(".verify.md")
    # and a refusal path: exit 1, nothing written (the graph re-fingerprints
    # the drifted working tree)
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    code = main(
        [
            "recheck",
            str(base),
            uid,
            "--verdict",
            "verify",
            "--evidence",
            "x",
            "--repo",
            str(repo),
        ]
    )
    err = capsys.readouterr()
    assert code == 1
    assert "E-MCP-DRIFT" in err.out


def test_search_hides_aliased_lineages_with_dedup_note(server, code_repo, base):
    """The same-as dedup: the aliased lineage is hidden from search results
    and surfaces only in the 'N more matched, deduplicated' note (owner
    §6.5); explain still reaches it with the pointer."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    dup_lineage = note_text.splitlines()[2].split()[1]
    dup_founder = note_text.splitlines()[1].split()[1]
    # A second lineage on the same symbol (the duplicate's canonical twin).
    other = note_args(
        repo, base, summary="Bring-up order twin", statement="Same fact, second writer."
    )
    other_text, _ = server.tool("note", other)
    canonical = other_text.splitlines()[2].split()[1]
    # The hand-written dedup event lives in the DUPLICATE lineage.
    same_as_id = later_ulid(dup_founder)
    write_event(
        base,
        f"2026-09/x/{same_as_id}.same-as.md",
        make_same_as(same_as_id, dup_lineage, dup_founder, canonical),
    )
    index_db_path(base, repo).unlink(missing_ok=True)  # force the auto rebuild

    text, is_error = server.tool(
        "search", {"symbol": SYM_A, "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert canonical in text
    assert dup_lineage not in text
    assert "deduplicated" in text

    explained, is_error = server.tool(
        "explain", {"lineage": dup_lineage, "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert f"same-as: duplicate of lineage {canonical}" in explained


# --- Phase 9 W1: the note amendment surface (`note` with `lineage`) ---------


def amend_args(repo: Path, base_dir: Path | None, lineage: str, **overrides) -> dict:
    args = {
        "statement": "start() must run before stop() in bring-up (amended).",
        "summary": "Bring-up order: start before stop",
        "repo_root": str(repo),
        "base": str(base_dir) if base_dir is not None else None,
        "anchors": [SYM_A, "tick"],
        "lineage": lineage,
        "reason": "v2: the code changed",
    }
    args.update(overrides)
    return args


def test_note_schema_declares_lineage_and_reason_with_required_unchanged():
    """The note schema carries the amendment parameters (`lineage`, `reason`)
    while `required` stays exactly the founder set — and no `contradicts`
    parameter exists (m3)."""
    from masora.mcp import TOOLS

    note = next(tool for tool in TOOLS if tool["name"] == "note")
    note_schema = note["inputSchema"]
    assert "lineage" in note_schema["properties"]
    assert "reason" in note_schema["properties"]
    assert "contradicts" not in note_schema["properties"]
    assert note_schema["required"] == ["statement", "summary", "repo_root"]


def test_note_founder_mode_keeps_its_field_set_key_order_and_reason_absent(server, code_repo, base):
    """The founder path is untouched by the amendment surface: same response
    line order, same event field order, and `reason` stays ABSENT (not null)."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False
    assert [line.split()[0] for line in text.splitlines()] == [
        "wrote",
        "id",
        "lineage",
        "anchors",
    ]
    rel = text.splitlines()[0].removeprefix("wrote ")
    raw = (base / rel).read_text(encoding="utf-8")
    top_keys = [
        line.split(":")[0].strip()
        for line in raw.splitlines()
        if line and not line.startswith((" ", "-", "---")) and ":" in line
    ]
    assert top_keys == [
        "format_version",
        "id",
        "lineage",
        "kind",
        "class",
        "source",
        "summary",
        "statement",
        "anchors",
        "recorded_at",
        "unanchored",
    ]
    data = load_frontmatter(raw, rel)
    assert "reason" not in data


def test_amendment_round_trip_displays_v2_unverified_then_verify_restores(server, code_repo, base):
    """The amendment is a new claim version of the SAME lineage: explain shows
    the v2 displayed and unverified; a subsequent verify restores verified."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    v2_id = text.splitlines()[1].split()[1]
    assert text.splitlines()[2] == f"lineage {founder}"
    explained, is_error = server.tool(
        "explain", {"lineage": founder, "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert f"displayed version: {v2_id}" in explained
    assert "unverified" in explained
    verify_text, is_error = server.tool(
        "verify",
        {"id": v2_id, "evidence": ["ok"], "repo_root": str(repo), "base": str(base)},
    )
    assert is_error is False, verify_text
    (status,) = build_index(base, repo).statuses
    assert status.verification == "verified(llm)"
    assert status.displayed == v2_id


def test_amendment_of_a_fully_refuted_lineage_works_and_displays(server, code_repo, base):
    """No displayed-version requirement: a fully-refuted lineage amends,
    inheriting from the newest eligible version (the founder here)."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool(
        "refute", {"id": founder, "reason": "wrong", "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    v2_id = text.splitlines()[1].split()[1]
    assert text.splitlines()[4] == f"supersedes {founder}"
    explained, is_error = server.tool(
        "explain", {"lineage": founder, "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is False
    assert f"displayed version: {v2_id}" in explained


def test_amendment_of_layer2_lineage_without_restating_the_block_inherits_it(
    server, code_repo, base
):
    """D2/D3: a layer-2 lineage amended WITHOUT restating the provenance block
    keeps layer: 2 and format_version: 2, inherits the evidence carrier, and
    the keyed layer-2 lookup still sees the lineage on its new version."""
    repo, _head = code_repo
    server.ready()
    evidence = ["fix commit: " + "a" * 40]
    text, is_error = server.tool("note", note_args(repo, base, **LAYER2_MARKING, evidence=evidence))
    assert is_error is False, text
    founder = text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    v2_rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / v2_rel).read_text(encoding="utf-8"), v2_rel)
    assert data["layer"] == 2
    assert data["format_version"] == 2
    for key, value in LAYER2_MARKING.items():
        assert data[key] == value
    assert data["evidence"] == evidence
    assert data["reason"] == "v2: the code changed"
    db = index_db_path(base, repo)
    assert build_index(base, repo).errors == []
    hits, _total, _hidden = search_layer2_capped(db, {"task_id": "BF-1234"})
    assert [hit.lineage for hit in hits] == [founder]


def test_amendment_of_decision_lineage_inherits_decision_and_format_version(
    server, code_repo, base
):
    """D3: an inherited `class: decision` (never passed — the MCP argument
    enum is structural|semantic) rides with format_version 2 and the evidence
    carrier."""
    repo, _head = code_repo
    decision_id = later_ulid("01J8Z3K000000000000000000A")
    write_event(
        base,
        f"2026-01/decision-{decision_id}/{decision_id}.claim.md",
        make_claim(
            decision_id,
            **{"class": "decision", "format_version": 2, "evidence": ["PR: org/repo#12"]},
        ),
    )
    server.ready()
    text, is_error = server.tool("note", amend_args(repo, base, decision_id))
    assert is_error is False, text
    v2_rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / v2_rel).read_text(encoding="utf-8"), v2_rel)
    assert data["class"] == "decision"
    assert data["format_version"] == 2
    assert data["evidence"] == ["PR: org/repo#12"]


def test_amendment_restating_decision_class_without_evidence_is_refused(server, code_repo, base):
    """The schema does NOT guard the coupling — the inheritance does: a
    restated class without its coupled field is refused by the dry pass
    (E-DECISION-UNACTED) and nothing is written."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder, **{"class": "decision"}))
    assert is_error is True
    assert "E-DECISION-UNACTED" in text
    assert len(list(base.rglob("*.claim.md"))) == 1


def test_amendment_of_aliased_lineage_refused_but_dangling_alias_amends(server, code_repo, base):
    """E-MCP-ALIASED on an ACTIVELY aliased lineage (amend the canonical
    instead); refuting the same-as deactivates the alias — the amendment
    then passes."""
    repo, _head = code_repo
    server.ready()
    dup_text, _ = server.tool("note", note_args(repo, base))
    dup_founder = dup_text.splitlines()[1].split()[1]
    dup_lineage = dup_text.splitlines()[2].split()[1]
    other_text, _ = server.tool(
        "note",
        note_args(repo, base, summary="Bring-up order twin", statement="Same fact, second writer."),
    )
    canonical = other_text.splitlines()[2].split()[1]
    same_as_id = later_ulid(dup_founder)
    write_event(
        base,
        f"2026-09/x/{same_as_id}.same-as.md",
        make_same_as(same_as_id, dup_lineage, dup_founder, canonical),
    )
    text, is_error = server.tool("note", amend_args(repo, base, dup_lineage))
    assert is_error is True
    assert "E-MCP-ALIASED" in text
    assert canonical in text
    text, is_error = server.tool(
        "refute",
        {"id": same_as_id, "reason": "not a duplicate", "repo_root": str(repo), "base": str(base)},
    )
    assert is_error is False
    text, is_error = server.tool("note", amend_args(repo, base, dup_lineage))
    assert is_error is False, text


def test_amendment_passes_on_a_genuinely_dangling_alias(server, code_repo, base):
    """A dangling alias — the newest ACTIVE same-as points at a canonical
    that resolves NOWHERE in the base (checker W_DANGLING, alias stays
    inactive, `alias_of` unset) — leaves the lineage folding to its own
    resolution: the amendment passes."""
    repo, _head = code_repo
    server.ready()
    dup_text, _ = server.tool("note", note_args(repo, base))
    dup_founder = dup_text.splitlines()[1].split()[1]
    dup_lineage = dup_text.splitlines()[2].split()[1]
    # A well-formed ULID defined NOWHERE in the base: the same-as canonical
    # dangles (warning, not E-SAME-AS — the canonical may arrive in a later PR).
    ghost_canonical = later_ulid(dup_founder)
    same_as_id = later_ulid(ghost_canonical)
    write_event(
        base,
        f"2026-09/x/{same_as_id}.same-as.md",
        make_same_as(same_as_id, dup_lineage, dup_founder, ghost_canonical),
    )
    assert check_base(base).errors == []
    text, is_error = server.tool("note", amend_args(repo, base, dup_lineage))
    assert is_error is False, text
    v2_rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / v2_rel).read_text(encoding="utf-8"), v2_rel)
    assert data["lineage"] == dup_lineage


def test_amendment_unknown_id_and_ambiguous_prefix_with_candidates(server, code_repo, base):
    """E-MCP-AMEND-UNKNOWN on an unknown id and on an ambiguous prefix — the
    candidates are named (the history idiom, this tool's own code)."""
    repo, _head = code_repo
    write_event(base, f"2026-09/y/{ULID_L1}.claim.md", make_claim(ULID_L1))
    write_event(
        base,
        "2026-09/y/01J8Z3K000000000000000000A.claim.md",
        make_claim("01J8Z3K000000000000000000A"),
    )
    server.ready()
    text, is_error = server.tool("note", amend_args(repo, base, "01J8Z3K0000000000000000009"))
    assert is_error is True
    assert "E-MCP-AMEND-UNKNOWN" in text
    text, is_error = server.tool("note", amend_args(repo, base, "01J8Z3K00000000000000000"))
    assert is_error is True
    assert "E-MCP-AMEND-UNKNOWN" in text
    assert "01J8Z3K000000000000000000A" in text and ULID_L1 in text


def test_amendment_of_a_founderless_lineage_is_refused(server, code_repo, base):
    """A lineage whose founding claim is absent cannot be amended —
    E-MCP-AMEND-UNKNOWN says the founder claim is absent."""
    repo, _head = code_repo
    v2_only = later_ulid("01J8Z3K000000000000000000A")
    write_event(
        base,
        f"2026-09/y/{v2_only}.claim.md",
        make_claim(v2_only, lineage=ULID_L1, reason="written without its founder"),
    )
    server.ready()
    text, is_error = server.tool("note", amend_args(repo, base, ULID_L1))
    assert is_error is True
    assert "E-MCP-AMEND-UNKNOWN" in text
    assert "founder claim is absent" in text


def test_amendment_of_a_tombstoned_input_id_refuses_with_the_new_lineage_remedy(
    server, code_repo, base
):
    """The tombstone ledger is consulted BEFORE the unknown-id refusal, keyed
    on the INPUT id: E-TOMBSTONED with the new-lineage remedy."""
    repo, _head = code_repo
    (base / "deleted.toml").write_text(
        f'[[deleted]]\nlineage = "{ULID_L1}"\nulids = ["{ULID_L1}"]\n', encoding="utf-8"
    )
    server.ready()
    text, is_error = server.tool("note", amend_args(repo, base, ULID_L1))
    assert is_error is True
    assert "E-TOMBSTONED" in text
    assert "NEW lineage" in text


def test_amendment_is_not_blocked_by_v1_anchor_drift(server, code_repo, base, stub_bin):
    """The amendment never re-fingerprints the old version: a drifted v1
    anchor set does not block writing the new version with fresh anchors."""
    repo, head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    founder = note_text.splitlines()[1].split()[1]
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / rel).read_text(encoding="utf-8"), rel)
    assert data["id"] != founder and data["lineage"] == founder


def test_amendment_without_reason_is_refused_by_the_schema_pass(server, code_repo, base):
    """No reason pre-check: the dry schema pass reports the missing v2 reason
    (E-SCHEMA) and nothing is written."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder, reason=None))
    assert is_error is True
    assert "E-SCHEMA" in text
    assert "reason is required for v2+ claims" in text
    assert len(list(base.rglob("*.claim.md"))) == 1


def test_note_reason_without_lineage_is_an_arg_error(server, code_repo, base):
    """m2: a reason records why a new VERSION exists — refused without
    `lineage` (E-MCP-ARGS)."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base, reason="why"))
    assert is_error is True
    assert "E-MCP-ARGS" in text
    assert not list(base.rglob("*.claim.md"))


def test_note_empty_lineage_is_an_arg_error(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool("note", amend_args(repo, base, ""))
    assert is_error is True
    assert "E-MCP-ARGS" in text
    assert not list(base.rglob("*.claim.md"))


def test_amendment_response_shape_version_supersedes_lineage_and_notes(server, code_repo, base):
    """D5: the amendment response keeps the founder line order and inserts
    `version N of lineage <ulid>` + `supersedes <displayed-ulid>`; the two
    notes (unverified, read-only index staleness) close the response."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    lines = text.splitlines()
    assert lines[0].startswith("wrote ")
    assert lines[1].startswith("id ")
    assert lines[2] == f"lineage {founder}"
    assert lines[3] == f"version 2 of lineage {founder}"
    assert lines[4] == f"supersedes {founder}"
    assert lines[5] == "anchors 2"
    notes = "\n".join(lines[6:])
    assert "note unverified until re-verified (verify the new version)" in notes
    assert "W-IDX-STALE" in notes
    assert "explain/history read the fresh fold" in notes


def test_structural_amendment_without_fresh_proof_query_is_refused(server, code_repo, base):
    """A structural amendment requires a FRESH proof_query: restating
    class: structural without one refuses (E-PROOFQUERY) and nothing is
    written."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool(
        "note", structural_note_args(repo, base, proof_query=make_proof_query())
    )
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder, **{"class": "structural"}))
    assert is_error is True
    assert "E-PROOFQUERY" in text
    assert "class: structural requires a non-null proof_query" in text
    assert len(list(base.rglob("*.claim.md"))) == 1


def test_structural_amendment_with_fresh_proof_query_succeeds(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool(
        "note", structural_note_args(repo, base, proof_query=make_proof_query())
    )
    founder = note_text.splitlines()[1].split()[1]
    fresh = make_proof_query(value=[SYM_B])
    text, is_error = server.tool(
        "note",
        amend_args(repo, base, founder, **{"class": "structural"}, proof_query=fresh),
    )
    assert is_error is False, text
    v2_rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / v2_rel).read_text(encoding="utf-8"), v2_rel)
    assert data["class"] == "structural"
    assert data["proof_query"] == fresh


def test_amendment_does_not_inherit_proof_query(server, code_repo, base):
    """Omitting class AND proof_query on a structural lineage inherits the
    structural class but NOT the recorded query: the amendment refuses
    (E-PROOFQUERY) instead of silently reusing the old proof."""
    repo, _head = code_repo
    server.ready()
    note_text, _ = server.tool(
        "note", structural_note_args(repo, base, proof_query=make_proof_query())
    )
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is True
    assert "E-PROOFQUERY" in text
    assert len(list(base.rglob("*.claim.md"))) == 1


def test_amendment_inherits_questions_and_keywords_when_not_restated(server, code_repo, base):
    """D1: questions and keywords are inherited like every other content
    field — the v2 carries the source version's lists verbatim."""
    repo, _head = code_repo
    server.ready()
    questions = ["Where is the bring-up order enforced?"]
    keywords = ["bring-up", "start ordering"]
    note_text, _ = server.tool(
        "note", note_args(repo, base, questions=questions, keywords=keywords)
    )
    founder = note_text.splitlines()[1].split()[1]
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    v2_rel = text.splitlines()[0].removeprefix("wrote ")
    data = load_frontmatter((base / v2_rel).read_text(encoding="utf-8"), v2_rel)
    assert data["questions"] == questions
    assert data["keywords"] == keywords


def test_drift_refusal_remedy_names_the_amendment_move(server, code_repo, base, stub_bin):
    """The E-MCP-DRIFT remedy text names `note` with the lineage ULID — the
    E-MCP-DRIFT promise the amendment surface exists to keep."""
    repo, head = code_repo
    server.ready()
    note_text, _ = server.tool("note", note_args(repo, base))
    founder = note_text.splitlines()[1].split()[1]
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    text, is_error = server.tool(
        "verify", {"id": founder, "evidence": ["x"], "repo_root": str(repo), "base": str(base)}
    )
    assert is_error is True
    assert "E-MCP-DRIFT" in text
    assert f"note with lineage: {founder}" in text


def test_amendment_unknown_lineage_refuses_before_the_anchor_pass(server, code_repo, base):
    """Resolution happens BEFORE the anchor pass: an unknown lineage refuses
    E-MCP-AMEND-UNKNOWN even with an anchor that would NOT resolve — the
    refusal must not be (and must not additionally carry) the anchor error,
    and no graph spawn happens on an unknown lineage."""
    repo, _head = code_repo
    server.ready()
    text, is_error = server.tool(
        "note", amend_args(repo, base, "01J8Z3K0000000000000000009", anchors=["no_such_symbol"])
    )
    assert is_error is True
    assert "E-MCP-AMEND-UNKNOWN" in text
    assert "E-MCP-ANCHOR" not in text
    assert "E-GRAPH-STALE" not in text
    assert "E-GRAPH-PROVIDER" not in text
    assert "E-GRAPH-ABSENT" not in text


def test_note_broken_provider_refuses_with_e_graph_provider(server, code_repo, base, stub_bin):
    """E-GRAPH-PROVIDER: a broken spawn (non-zero exit) with a store present —
    the write gate re-index remedy, not a retry-first one (a broken binary is
    not transient)."""
    repo, _head = code_repo
    install_stub_cppgraph(stub_bin, fingerprint_doc(repo, SHA, {}, []), mode="exit")
    server.ready()
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is True
    assert "E-GRAPH-PROVIDER" in text
    assert "the session owner owns the cppgraph re-index" in text
    assert not list(base.rglob("*.md"))


def test_midverify_spawn_break_refuses_retry_first(server, code_repo, base, stub_bin):
    """The spawn broke between the registry probe and the per-identity
    fingerprint (mid-verify): E-GRAPH-PROVIDER with the RETRY-FIRST remedy —
    the retry costs one spawn, the re-index a full build."""
    from masora import cppgraph
    from masora.mcp import _fresh_anchor_evidence
    from masora.write import WriteError

    repo, _head = code_repo
    server.ready()

    def boom(kind, identity):
        raise cppgraph.ProviderUnavailable("cppgraph find timed out")

    registry = cppgraph.CppgraphRegistry(
        boom, boom, db=repo / ".cppgraph" / "x.graph.db", graph_commit=SHA, reason=None, code=None
    )
    claim = SimpleNamespace(
        anchors=[SimpleNamespace(identity=SYM_A)],
        record=SimpleNamespace(claim_class="semantic", lineage=ULID_L1),
    )
    with pytest.raises(WriteError) as excinfo:
        _fresh_anchor_evidence(registry, claim)
    text = excinfo.value.diags[0].render()
    assert "E-GRAPH-PROVIDER" in text
    assert "retry the call first" in text
    assert "verify/recheck refuse to guess" in text


# --- Phase 9 W3: the pre-write duplicate-candidate sweep --------------------


def dup_args(repo: Path, base_dir: Path | None, **overrides) -> dict:
    """A note whose text is disjoint from `note_args`' (no shared token)."""
    args = {
        "statement": "The util module exports the checkpoint helper for tests.",
        "summary": "Checkpoint helper exports",
        "repo_root": str(repo),
        "base": str(base_dir) if base_dir is not None else None,
        "anchors": [SYM_B],
    }
    args.update(overrides)
    return args


def candidate_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("duplicate candidate")]


def test_keyword_bridge_fires_with_zero_statement_overlap(server, code_repo, base):
    """The exact-token bridge over BOTH sides' declared keywords fires on its
    own (0.3 >= DUP_MIN_SCORE) even with zero summary/statement overlap —
    the rollout's missed-claim scenario (same fact, different vocabulary)."""
    repo, _head = code_repo
    server.ready()
    first, _ = server.tool("note", note_args(repo, base, keywords=["bringup"]))
    founder = first.splitlines()[1].split()[1]
    text, is_error = server.tool("note", dup_args(repo, base, keywords=["bringup"]))
    assert is_error is False, text
    assert f"duplicate candidate lineage {founder}" in text
    assert "W-DUP-CANDIDATES" in text
    assert "questions/keywords bridge" in text
    # Founder mode: the gc remedy names the freshly minted lineage uid.
    assert "gc --lineage" in text


def test_anchor_overlap_fires_with_zero_text_overlap(server, code_repo, base):
    """Two shared anchor identities carry a candidate over the floor alone
    (0.4) — the additive bonus, never an unconditional inclusion."""
    repo, _head = code_repo
    server.ready()
    first, _ = server.tool("note", note_args(repo, base))
    founder = first.splitlines()[1].split()[1]
    text, is_error = server.tool("note", dup_args(repo, base, anchors=[SYM_A, "tick"]))
    assert is_error is False, text
    assert f"duplicate candidate lineage {founder}" in text
    assert "2 shared anchor(s)" in text


def test_amendment_excludes_its_own_lineage_from_the_sweep(server, code_repo, base):
    """Amending a lineage never lists that lineage as its own duplicate —
    a version of the same lineage is not a duplicate of itself."""
    repo, _head = code_repo
    server.ready()
    first, _ = server.tool("note", note_args(repo, base, keywords=["bringup"]))
    founder = first.splitlines()[1].split()[1]
    other, _ = server.tool("note", dup_args(repo, base, keywords=["bringup"]))
    assert f"duplicate candidate lineage {founder}" in other
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    assert f"duplicate candidate lineage {founder}" not in text
    # The sweep still ran: the OTHER lineage (shared keyword) is listed.
    assert "W-DUP-CANDIDATES" in text


def test_aliased_lineage_never_listed_canonical_listed(server, code_repo, base):
    """An actively-aliased lineage is already deduplicated: the sweep skips
    it entirely and lists the CANONICAL twin it folds into."""
    repo, _head = code_repo
    server.ready()
    canon_text, _ = server.tool("note", note_args(repo, base))
    canonical = canon_text.splitlines()[1].split()[1]
    dup_id = later_ulid(ULID_L1)
    write_event(
        base,
        f"2026-09/x/{dup_id}.claim.md",
        make_claim(
            dup_id,
            summary="Bring-up order: start before stop",
            statement="start() must run before stop() in bring-up.",
        ),
    )
    same_as_id = later_ulid(dup_id)
    write_event(
        base,
        f"2026-09/x/{same_as_id}.same-as.md",
        make_same_as(same_as_id, dup_id, dup_id, canonical),
    )
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False, text
    assert f"duplicate candidate lineage {canonical}" in text
    assert dup_id not in text


def test_candidate_cap_three_and_anchor_only_cap_one(server, code_repo, base):
    """At most 3 candidates are listed, and at most 1 of them is an
    anchor-ONLY match (hub containment)."""
    from masora.dupes import DUP_MAX_CANDIDATES

    repo, _head = code_repo
    server.ready()
    twins = [
        server.tool("note", note_args(repo, base, anchors=[SYM_B]))[0].splitlines()[1].split()[1]
        for _ in range(2)
    ]
    hubs = [
        server.tool("note", dup_args(repo, base, anchors=[SYM_A, "tick"]))[0]
        .splitlines()[1]
        .split()[1]
        for _ in range(2)
    ]
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False, text
    cands = candidate_lines(text)
    assert len(cands) == DUP_MAX_CANDIDATES
    listed = {line.split()[3] for line in cands}
    # Explicit expectation, not signal-string sniffing: the twins share the
    # final note's full text (lexical part above the floor — not anchor-only);
    # the hubs share NO text tokens with it (lexical part 0 — anchor-only,
    # capped at one).
    assert set(twins) <= listed
    anchor_only = listed & set(hubs)
    assert len(anchor_only) == 1
    assert listed == set(twins) | anchor_only


def test_refused_note_pays_no_scan_cost(server, code_repo, base):
    """A refused note never runs the sweep: the anchor pass refuses
    (E-MCP-ANCHOR) before the shared pass, so the response carries no
    candidate lines even with a near-duplicate in the base."""
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    text, is_error = server.tool("note", note_args(repo, base, anchors=["t"]))
    assert is_error is True
    assert "E-MCP-ANCHOR" in text
    assert "W-DUP-CANDIDATES" not in text
    assert "duplicate candidate" not in text
    assert len(list(base.rglob("*.claim.md"))) == 1


def test_founder_response_without_candidates_keeps_w1_byte_shape(server, code_repo, base):
    """With no candidate, the founder response is exactly the W1-pinned
    shape — the sweep adds nothing (byte-identity holds when silent)."""
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    text, is_error = server.tool("note", dup_args(repo, base))
    assert is_error is False, text
    assert [line.split()[0] for line in text.splitlines()] == [
        "wrote",
        "id",
        "lineage",
        "anchors",
    ]


def test_candidates_come_after_the_w1_closing_notes(server, code_repo, base):
    """The candidate lines + W-DUP-CANDIDATES append AFTER the W1 closing
    notes — the notes still close the amendment response proper."""
    repo, _head = code_repo
    server.ready()
    first, _ = server.tool("note", note_args(repo, base))
    founder = first.splitlines()[1].split()[1]
    second, _ = server.tool("note", note_args(repo, base))
    assert "W-DUP-CANDIDATES" in second  # the twin is listed for the founder
    text, is_error = server.tool("note", amend_args(repo, base, founder))
    assert is_error is False, text
    lines = text.splitlines()
    notes_end = next(
        i for i, line in enumerate(lines) if "explain/history read the fresh fold" in line
    )
    first_cand = next(i for i, line in enumerate(lines) if line.startswith("duplicate candidate"))
    assert notes_end < first_cand
    assert lines[-1].startswith("warning W-DUP-CANDIDATES")
    # Amendment mode: the version is already written and unpublished — the
    # remedy names the do-not-publish action and the same-as placement (the
    # event lives in the DUPLICATE lineage: its own founder as targets, the
    # candidate lineage's founder as canonical), NEVER a `masora gc
    # --lineage` on the minted VERSION uid (gc resolves lineages only); the
    # candidate-lineage pointer stays.
    assert "gc --lineage" not in text
    assert "do not run sync" in lines[-1]
    assert "same-as event in the DUPLICATE lineage" in lines[-1]
    assert "canonical = the candidate lineage's founder" in lines[-1]
    assert "reason mandatory" in lines[-1]
    assert "note with lineage: <candidate-ulid>" in lines[-1]


def test_sweep_failure_degrades_to_no_lines():
    """The advisory precedent: any sweep exception degrades to no lines and
    never breaks the write."""
    from masora.mcp import _duplicate_sweep_lines

    class Boom:
        @property
        def records(self):
            raise RuntimeError("boom")

    data = {"summary": "s", "statement": "t", "anchors": []}
    assert _duplicate_sweep_lines(Boom(), data, False, None, "01J8Z3K0000000000000000000") == []


def test_sweep_over_the_lineage_cap_skips_non_silently():
    """DUP_MAX_LINEAGES guard: past the cap the sweep skips, and the skip is
    NON-silent — the response carries an explicit note line."""
    from types import SimpleNamespace

    from masora.dupes import DUP_MAX_LINEAGES
    from masora.mcp import _duplicate_sweep_lines

    records = [
        SimpleNamespace(
            id=str(i),
            lineage=str(i),
            summary="s",
            statement="t",
            questions=(),
            keywords=(),
            anchor_identities=(),
        )
        for i in range(DUP_MAX_LINEAGES + 1)
    ]
    shared = SimpleNamespace(
        records=records,
        envelopes=[
            {"lineage": str(i), "displayed": str(i), "alias_of": None}
            for i in range(DUP_MAX_LINEAGES + 1)
        ],
    )
    lines = _duplicate_sweep_lines(
        shared, {"summary": "s", "statement": "t", "anchors": []}, False, None, "UID"
    )
    assert len(lines) == 1
    assert "sweep skipped" in lines[0]
    assert str(DUP_MAX_LINEAGES) in lines[0]


def test_sweep_never_needs_the_index(server, code_repo, base):
    """Fresh-clone identical: the sweep reads the shared check pass, never
    the search index — candidates fire with no index DB on disk."""
    repo, _head = code_repo
    server.ready()
    assert not index_db_path(base, repo).exists()
    server.tool("note", note_args(repo, base))
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False, text
    assert "W-DUP-CANDIDATES" in text
    assert not index_db_path(base, repo).exists()


def test_layer2_lineage_is_a_candidate_source(server, code_repo, base):
    """Layer-2/decision claims ARE sources: a hand-written layer-2 lineage
    with matching text is listed as a candidate."""
    repo, _head = code_repo
    server.ready()
    write_event(
        base,
        f"2026-09/x/{ULID_L2}.claim.md",
        make_claim(
            ULID_L2,
            format_version=2,
            layer=2,
            origin="redwood-bf-triage",
            entry_kind="known_issue",
            task_id="T-42",
            revision="rev-1",
            error_class="hang",
            summary="Bring-up order: start before stop",
            statement="start() must run before stop() in bring-up.",
            anchors=[anchor(identity=SYM_A)],
        ),
    )
    text, is_error = server.tool("note", note_args(repo, base))
    assert is_error is False, text
    assert f"duplicate candidate lineage {ULID_L2}" in text
    assert "W-DUP-CANDIDATES" in text


# --- list_stale filters (Phase 9 W4) ---------------------------------------


def _stale_note_setup(server, code_repo, base, stub_bin):
    """One note + a working-tree drift under the SAME graph fingerprints —
    the note's lineage goes stale on the next build."""
    repo, head = code_repo
    server.ready()
    note, _ = server.tool("note", note_args(repo, base))
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    install_stub_graph(
        stub_bin,
        repo,
        head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    return repo, note


def test_list_stale_flag_narrows_the_population(server, code_repo, base, stub_bin):
    repo, _ = _stale_note_setup(server, code_repo, base, stub_bin)
    common = {"repo_root": str(repo), "base": str(base)}
    text, is_error = server.tool("list_stale", {**common, "flag": "stale"})
    assert is_error is False
    assert text.startswith("re-check (1):")
    for flag in (
        "restored",
        "unknown",
        "suspect",
        "doubted",
        "pending",
        "unanchored",
        "off-version",
    ):
        text, is_error = server.tool("list_stale", {**common, "flag": flag})
        assert is_error is False, flag
        assert text == "no stale lineages", flag


def test_list_stale_flag_validation_refuses_unknown_empty_non_string(server, code_repo, base):
    repo, _head = code_repo
    server.ready()
    for bad in ("nonsense", "", 3):
        text, is_error = server.tool(
            "list_stale", {"repo_root": str(repo), "base": str(base), "flag": bad}
        )
        assert is_error is True, bad
        assert "E-MCP-ARGS" in text, bad


def test_list_stale_zone_matches_home_basename_and_full_path_case_folded(
    server, code_repo, base, stub_bin
):
    repo, note = _stale_note_setup(server, code_repo, base, stub_bin)
    common = {"repo_root": str(repo), "base": str(base)}
    rel = note.splitlines()[0].split()[1]
    month = rel.split("/")[0]
    for zone in ("bring-up-order", "BRING-UP-ORDER", month):
        text, is_error = server.tool("list_stale", {**common, "zone": zone})
        assert is_error is False, zone
        assert text.startswith("re-check (1):"), zone
    text, _ = server.tool("list_stale", {**common, "zone": "zzz-no-such-zone"})
    assert text == "no stale lineages"


def test_list_stale_limit_caps_and_reports_the_omission(server, code_repo, base, stub_bin):
    repo, _ = _stale_note_setup(server, code_repo, base, stub_bin)
    common = {"repo_root": str(repo), "base": str(base)}
    text, is_error = server.tool("list_stale", {**common, "limit": 0})
    assert is_error is False
    assert "re-check" not in text
    assert stale_omitted_line(1) in text
    uncapped, _ = server.tool("list_stale", common)
    assert "more stale lineage(s)" not in uncapped


def test_list_stale_no_arg_body_is_byte_identical_with_explicit_nones(
    server, code_repo, base, stub_bin
):
    repo, _ = _stale_note_setup(server, code_repo, base, stub_bin)
    common = {"repo_root": str(repo), "base": str(base)}
    omitted, _ = server.tool("list_stale", common)
    explicit, _ = server.tool("list_stale", {**common, "flag": None, "zone": None, "limit": None})
    assert omitted == explicit
    assert omitted.startswith("re-check (1):")


def test_list_stale_gains_the_w_idx_stale_header_when_stale(server, code_repo, base, stub_bin):
    repo, _ = _stale_note_setup(server, code_repo, base, stub_bin)
    common = {"repo_root": str(repo), "base": str(base)}
    # first call auto-builds the index (fresh — no warning)
    text, _ = server.tool("list_stale", common)
    assert "W-IDX-STALE" not in text
    # a second note written after the build moment makes the index stale on
    # the filesystem-freshness axis (its mtime is pushed past the tolerance —
    # a note written milliseconds after the build is within it)
    note2, _ = server.tool("note", note_args(repo, base, summary="Second lineage altogether"))
    rel2 = note2.splitlines()[0].split()[1]
    future = datetime.now(UTC).timestamp() + 30
    os.utime(base / rel2, (future, future))
    text, is_error = server.tool("list_stale", common)
    assert is_error is False
    lines = text.splitlines()
    assert lines[0].startswith("warning W-IDX-STALE")
    assert lines[1] == "re-check (1):"  # the second note is NOT in the index yet


def test_list_stale_rebuilds_a_schema_mismatched_index(server, code_repo, base, stub_bin):
    repo, _head = code_repo
    server.ready()
    server.tool("note", note_args(repo, base))
    (repo / "mongo" / "engine.cpp").write_text(
        SOURCE.replace("    stop();", "    halt();"), encoding="utf-8"
    )
    install_stub_graph(
        stub_bin,
        repo,
        _head,
        {
            SYM_A: ("mongo/engine.cpp", 1, 4),
            SYM_B: ("mongo/engine.cpp", 5, 6),
            SYM_C: ("mongo/engine.cpp", 7, 8),
        },
        [(SYM_A, SYM_B), (SYM_A, SYM_C)],
    )
    text, is_error = server.tool("list_stale", {"repo_root": str(repo), "base": str(base)})
    assert is_error is False  # auto-built
    db = index_db_path(base, repo)
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
        conn.commit()
    finally:
        conn.close()
    text, is_error = server.tool("list_stale", {"repo_root": str(repo), "base": str(base)})
    assert is_error is False
    assert "E-IDX-CORRUPT" not in text
    assert "re-check (1):" in text
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        stored = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    finally:
        conn.close()
    assert stored == SCHEMA_VERSION
