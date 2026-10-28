import os
from pathlib import Path

import pytest
from helpers import ULID_L1, make_claim, make_verify, write_event

from masora.sync import REPO_LOCATION_ENV_VARS


@pytest.fixture(scope="session", autouse=True)
def _clean_git_environ():
    """Pop repo-location GIT_* variables for the test session."""
    saved = {name: os.environ.pop(name) for name in REPO_LOCATION_ENV_VARS if name in os.environ}
    yield
    os.environ.update(saved)


@pytest.fixture
def stub_bin(tmp_path, monkeypatch) -> Path:
    """A bin dir placed FIRST on PATH for stub `cppgraph` executables
    (helpers.install_stub_cppgraph / install_stub_graph). The suite never
    depends on a real cppgraph install: every test exercising the provider
    requests this fixture and installs a stub emitting a golden contract
    document. PATH is prepended, not replaced — a test that must prove the
    absent-binary behavior replaces PATH instead (monkeypatch.setenv)."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


@pytest.fixture
def base(tmp_path) -> Path:
    path = tmp_path / "base"
    path.mkdir()
    (path / "base.toml").write_text('name = "test-base"\ncode_remotes = []\n', encoding="utf-8")
    return path


@pytest.fixture
def single_claim_base(base) -> Path:
    write_event(base, "2026-09/x/01J8Z3K0000000000000000000.claim.md", make_claim(ULID_L1))
    return base


@pytest.fixture
def claimed_base(base) -> Path:
    write_event(base, "2026-09/x/01J8Z3K0000000000000000000.claim.md", make_claim(ULID_L1))
    write_event(
        base,
        "2026-09/x/01J8Z3K0000000000000000001.verify.md",
        make_verify("01J8Z3K0000000000000000001", ULID_L1, ULID_L1),
    )
    return base
