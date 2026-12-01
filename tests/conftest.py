import pytest


@pytest.fixture(autouse=True)
def local_workspace_by_default(monkeypatch):
    """Workflow tests use an isolated local workspace. Account tests opt in explicitly."""
    monkeypatch.setenv("TRIPWEAVE_REQUIRE_ACCOUNTS", "false")
