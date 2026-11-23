import anyio
from mcp.types import CallToolResult

from wb_mcp.server import create_server


def test_bot_can_identify_release_and_read_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_MCP_TOOLSET", "full")
    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "changes.db"))
    server = create_server()
    assert server._mcp_server.create_initialization_options().server_version == "3.0.0"

    async def check():
        names = {tool.name for tool in await server.list_tools()}
        assert "wb_changes_journal" in names
        result = await server.call_tool(
            "wb_changes_journal",
            {"payload": {"date_from": "2026-11-16", "date_to": "2026-11-22"}},
        )
        assert isinstance(result, tuple) and isinstance(result[1], dict)
        assert result[1]["changes"] == []
        assert result[1]["server_version"] == "3.0.0"
        invalid = await server.call_tool("wb_apply_change", {})
        assert (
            isinstance(invalid, CallToolResult)
            and invalid.structuredContent is not None
        )
        assert invalid.structuredContent["server_version"] == "3.0.0"

    anyio.run(check)
