"""Legacy catalog tests explicitly exercise the complete optional tool profile."""

import pytest


@pytest.fixture(autouse=True)
def full_tool_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("WB_MCP_TOOLSET", "full")
    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "wb-state.sqlite3"))
