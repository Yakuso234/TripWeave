import pytest


@pytest.fixture(autouse=True)
def local_workspace_by_default(monkeypatch):
    """Workflow tests use an isolated local workspace. Account tests opt in explicitly."""
    monkeypatch.setenv("TRIPWEAVE_REQUIRE_ACCOUNTS", "false")


@pytest.fixture(autouse=True)
def draft_first_comparison_fixtures(monkeypatch):
    """Existing scripted transcripts describe the retained draft-first protocol."""
    monkeypatch.setenv("TRIPWEAVE_EVIDENCE_FIRST", "false")
