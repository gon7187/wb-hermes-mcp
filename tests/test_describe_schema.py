"""Operation help must agree with the registered, aliased input schema."""

import asyncio
from datetime import timedelta
from typing import Any

from wb_mcp.changes import ChangeStore
from wb_mcp.server import READ_ANNOTATIONS, PayloadModel, SafeFastMCP, create_server
from wb_mcp.shaping import closed_date


def content(result: Any) -> dict[str, Any]:
    assert isinstance(result, tuple) and isinstance(result[1], dict)
    return result[1]


def test_entire_registry_describes_required_and_optional_schema_fields(monkeypatch):
    monkeypatch.setenv("WB_MCP_TOOLSET", "full")
    server = create_server(token="test")
    assert isinstance(server, SafeFastMCP)

    async def check():
        tools = await server.list_tools()
        for tool in tools:
            result = content(
                await server.call_tool(
                    "wb_describe_operation", {"tool_name": tool.name}
                )
            )
            schema = tool.inputSchema.get("properties", {}).get(
                "payload", tool.inputSchema
            )
            required = set(schema.get("required", []))
            assert set(result["required_payload_keys"]) == required, tool.name
            assert (
                set(result["optional_payload_keys"])
                == set(schema.get("properties", {})) - required
            ), tool.name
            assert result["input_schema"] == tool.inputSchema
            spec = server._input_specs.get(tool.name)
            if spec:
                example = result["example_call"]
                values = example.get("payload", {}) if spec.payload_wrapped else example
                values = {
                    k: v
                    for k, v in values.items()
                    if k not in {"detail", "max_bytes", "dry_run"}
                }
                spec.model.model_validate(values)

    asyncio.run(check())


def test_deposit_describes_idempotency_and_actual_plan_ttl(monkeypatch):
    monkeypatch.setenv("WB_MCP_TOOLSET", "full")
    server = create_server(
        token="test", change_store=ChangeStore(timedelta(seconds=47))
    )
    result = content(
        asyncio.run(
            server.call_tool(
                "wb_describe_operation",
                {"tool_name": "wb_plan_deposit_campaign_budget"},
            )
        )
    )
    assert "idempotency_key" in result["required_payload_keys"]
    assert result["dry_run_supported"] is True
    assert result["returns_readback"] is True
    assert result["idempotent"] is True
    assert result["plan_ttl_sec"] == 47
    assert result["defaults"]["source_type"] == 1
    assert result["enums"]["source_type"] == [0, 1, 3]
    assert result["example_call"]["payload"]["idempotency_key"]


def test_nested_aliases_enums_and_defaults_are_retained(monkeypatch):
    monkeypatch.setenv("WB_MCP_TOOLSET", "full")
    server = create_server(token="test")
    bids = content(
        asyncio.run(
            server.call_tool(
                "wb_describe_operation", {"tool_name": "wb_plan_update_bids"}
            )
        )
    )
    assert bids["enums"]["bids[].placement"] == [
        "search",
        "recommendations",
        "combined",
    ]
    cards = content(
        asyncio.run(
            server.call_tool("wb_describe_operation", {"tool_name": "wb_list_cards"})
        )
    )
    assert cards["defaults"]["detail"] == "compact"
    assert "updatedAt" in str(cards["input_schema"])
    assert "updated_at" not in str(cards["input_schema"])
    assert cards["defaults"]["settings"]["cursor"]["nmID"] is None
    stats = content(
        asyncio.run(
            server.call_tool(
                "wb_describe_operation", {"tool_name": "wb_get_campaign_stats"}
            )
        )
    )
    assert stats["defaults"]["date_to"] == closed_date().isoformat()
    assert stats["plan_ttl_sec"] is None
    assert stats["idempotent"] is True


def test_describe_does_not_advertise_hidden_profile_tools(monkeypatch):
    monkeypatch.setenv("WB_MCP_TOOLSET", "ads")
    server = create_server(token="test")
    hidden = content(
        asyncio.run(
            server.call_tool(
                "wb_describe_operation", {"tool_name": "wb_plan_update_cards"}
            )
        )
    )
    assert hidden["error"]["kind"] == "unknown_tool"
    shown = content(
        asyncio.run(
            server.call_tool(
                "wb_describe_operation", {"tool_name": "wb_plan_update_bids"}
            )
        )
    )
    assert shown["profile"] == "ads"


def test_newly_registered_model_requires_no_handwritten_help(monkeypatch):
    from typing import Literal

    from pydantic import Field

    monkeypatch.setenv("WB_MCP_TOOLSET", "full")
    server = create_server(token="test")
    assert isinstance(server, SafeFastMCP)

    class ProbePayload(PayloadModel):
        internal_id: int = Field(alias="publicId")
        zone: Literal["search", "recommendations"] = "search"

    @server.tool(
        name="wb_schema_probe", annotations=READ_ANNOTATIONS, structured_output=True
    )
    def probe(payload: object = None) -> dict[str, object]:
        return {}

    server.register_payload_input("wb_schema_probe", ProbePayload, required=True)
    result = content(
        asyncio.run(
            server.call_tool("wb_describe_operation", {"tool_name": "wb_schema_probe"})
        )
    )
    assert result["required_payload_keys"] == ["publicId"]
    assert result["defaults"]["zone"] == "search"
    assert result["enums"]["zone"] == ["search", "recommendations"]
    ProbePayload.model_validate(result["example_call"]["payload"])
