"""Public read budgets, profiles, aggregation and default closed periods."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from wb_mcp.server import CampaignStatsPayload, DateRangePayload, create_server
from wb_mcp.shaping import aggregate_clusters, closed_date, shape_result


class ReadGateway:
    def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        return {
            "data": [
                {
                    "id": 1,
                    "apps": [{"appType": 1}],
                    "days": [1],
                    "stat": {"spend": 4},
                    "appType": 2,
                }
            ]
        }

    def write(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        raise AssertionError("read test must never write")


def body(result: Any) -> dict[str, Any]:
    if isinstance(result, tuple):
        return result[1]
    return result.structuredContent


def test_default_profile_registers_at_most_22_and_blocks_hidden_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WB_MCP_TOOLSET", raising=False)
    mcp = create_server(gateway=ReadGateway())
    tools = asyncio.run(mcp.list_tools())
    names = {tool.name for tool in tools}
    assert len(names) <= 22
    assert "wb_get_search_cluster_stats" in names
    assert "wb_plan_update_cards" not in names
    assert (
        body(asyncio.run(mcp.call_tool("wb_plan_update_cards", {"payload": {}})))["ok"]
        is False
    )
    assert "wb_plan_update_cards" not in {
        tool.name for tool in mcp._tool_manager.list_tools()
    }


def test_all_reads_and_plans_expose_common_options() -> None:
    tools = asyncio.run(create_server(gateway=ReadGateway()).list_tools())
    for tool in tools:
        props = tool.inputSchema["properties"]
        if tool.annotations and tool.annotations.readOnlyHint:
            assert props["detail"]["default"] == "compact", tool.name
            assert props["max_bytes"]["default"] == 20000, tool.name
        elif tool.name.startswith("wb_plan_"):
            assert props["dry_run"]["default"] is False, tool.name


def test_compact_omits_platforms_and_raw_statistics_full_retains_them() -> None:
    mcp = create_server(gateway=ReadGateway())
    compact = body(asyncio.run(mcp.call_tool("wb_list_prices", {})))
    assert compact["data"] == [{"id": 1}]
    full = body(asyncio.run(mcp.call_tool("wb_list_prices", {"detail": "full"})))
    assert full["data"][0]["appType"] == 2
    assert full["closed_through"] == closed_date().isoformat()
    assert full["truncated"] is False


def test_budget_preserves_complete_redacted_dump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WB_MCP_DUMP_DIR", str(tmp_path))
    monkeypatch.setenv("WB_API_TOKEN", "do-not-disclose")
    raw = {
        "rows": [{"id": i, "description": "x" * 100, "spend": 2} for i in range(100)],
        "token": "do-not-disclose",
        "message": "do-not-disclose",
    }
    result = shape_result("wb_test", raw, "compact", 1024)
    assert (
        len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        <= 1024
    )
    assert result["truncated"] is True
    assert result["total_rows"] == 100
    assert result["returned_rows"] < 100
    assert result["aggregation"]["totals"]["spend"] == 200
    dump = Path(result["dump_path"])
    assert len(json.loads(dump.read_text())["rows"]) == 100
    assert "do-not-disclose" not in dump.read_text()
    assert dump.stat().st_mode & 0o777 == 0o600
    assert len(raw["rows"]) == 100


def test_closed_date_defaults_and_cluster_unknowns() -> None:
    model = CampaignStatsPayload(campaign_ids=[1])
    assert model.date_to == closed_date()
    assert model.date_from == closed_date() - timedelta(days=6)
    assert DateRangePayload().date_to == closed_date()
    rows = aggregate_clusters(
        {
            "dailyStats": [
                {
                    "stat": {
                        "normQuery": "a",
                        "views": 20,
                        "clicks": 2,
                        "orders": 0,
                        "atbs": 0,
                        "spend": 10,
                        "avgPosition": 60,
                    }
                },
                {
                    "stat": {
                        "normQuery": "a",
                        "views": 40,
                        "clicks": 4,
                        "orders": 0,
                        "atbs": 0,
                        "spend": 20,
                        "avgPosition": 90,
                    }
                },
                {"stat": {"normQuery": "b", "views": 100}},
            ]
        }
    )
    assert rows[0]["spend"] == 30
    assert rows[0]["avg_pos"] == 80
    assert rows[0]["junk"] is True
    assert rows[1]["orders"] is None
    assert rows[1]["junk"] is None
    assert rows[1]["missing_reason"]["orders"] == "not_returned_by_wb"


def test_four_cluster_campaigns_top_15_fit_eight_kib_and_limit_is_explicit() -> None:
    class ClusterGateway(ReadGateway):
        def __init__(self) -> None:
            self.calls = 0

        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            self.calls += 1
            return {
                "items": [
                    {
                        "advertId": campaign,
                        "nmId": 1,
                        "dailyStats": [
                            {
                                "stat": {
                                    "normQuery": f"query-{query}",
                                    "views": 100,
                                    "clicks": 10,
                                    "orders": 1,
                                    "atbs": 2,
                                    "spend": query,
                                    "avgPosition": 10,
                                }
                            }
                            for query in range(20)
                        ],
                    }
                    for campaign in range(4)
                ]
            }

    gateway = ClusterGateway()
    mcp = create_server(gateway=gateway)
    args = {"payload": {"items": [{"campaign_id": i, "nm_id": 1} for i in range(4)]}}
    result = body(asyncio.run(mcp.call_tool("wb_get_search_cluster_stats", args)))
    assert (
        len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        <= 8192
    )
    assert result["truncated"] is False
    assert sum(len(item["clusters"]) for item in result["items"]) == 15
    assert result["top_scope"] == "request"
    assert result["total_rows"] == 80
    assert result["returned_rows"] == 15
    assert result["items"][0]["clusters"][0]["spend"] == 19
    assert result["items"][0]["total_rows"] == 20
    bad = body(
        asyncio.run(
            mcp.call_tool(
                "wb_get_search_cluster_stats",
                {
                    "payload": {
                        "items": [{"campaign_id": i, "nm_id": 1} for i in range(61)]
                    }
                },
            )
        )
    )
    assert bad["error"]["kind"] == "limit_exceeded"
    assert bad["error"]["limit"] == 60
    assert gateway.calls == 1


def test_statistics_reject_today_but_request_log_and_journal_accept_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import ValidationError

    from wb_mcp.server import JournalDateRangePayload

    today = closed_date() + timedelta(days=1)
    with pytest.raises(ValidationError, match="yesterday"):
        CampaignStatsPayload(campaign_ids=[1], date_to=today)
    with pytest.raises(ValidationError, match="yesterday"):
        DateRangePayload(date_to=today)
    assert JournalDateRangePayload(date_from=today, date_to=today).date_to == today
    monkeypatch.setenv("WB_MCP_REQUEST_LOG_DIR", str(tmp_path))
    mcp = create_server(gateway=ReadGateway())
    result = body(
        asyncio.run(
            mcp.call_tool(
                "wb_request_log", {"date": today.isoformat(), "format": "jsonl"}
            )
        )
    )
    assert result["date"] == today.isoformat()
    assert result["closed_through"] == closed_date().isoformat()
    assert isinstance(result["jsonl"], str)


def test_live_stats_include_today_is_explicit_and_never_allows_future() -> None:
    from pydantic import ValidationError

    today = closed_date() + timedelta(days=1)
    permitted = CampaignStatsPayload(
        campaign_ids=[1], date_from=today, date_to=today, include_today=True
    )
    assert permitted.date_to == today
    with pytest.raises(ValidationError, match="today"):
        CampaignStatsPayload(
            campaign_ids=[1], date_to=today + timedelta(days=1), include_today=True
        )
    mcp = create_server(gateway=ReadGateway())
    result = body(
        asyncio.run(
            mcp.call_tool(
                "wb_get_campaign_stats",
                {
                    "payload": {
                        "campaign_ids": [1],
                        "date_from": today.isoformat(),
                        "date_to": today.isoformat(),
                        "include_today": True,
                    }
                },
            )
        )
    )
    assert result["closed_through"] == closed_date().isoformat()
