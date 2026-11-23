"""Public bid plans use RUB and refuse unverified/unsafe bids before writes."""

from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from wb_mcp.server import create_server


@pytest.fixture
def anyio_backend():
    return "asyncio"


class BidGateway:
    def __init__(self, *, enabled=True, minimum: int | None = 10000):
        self.calls = []
        self.enabled = enabled
        self.minimum = minimum

    def read(self, operation: str, payload: dict[str, object]) -> dict[str, Any]:
        self.calls.append(("read", operation, payload))
        if operation == "get_campaign":
            return {
                "adverts": [
                    {
                        "id": payload["campaign_id"],
                        "bid_type": "manual",
                        "settings": {
                            "payment_type": "cpm",
                            "placements": {
                                "search": self.enabled,
                                "recommendations": True,
                            },
                        },
                        "nm_settings": [
                            {"nm_id": 2, "bids_kopecks": {"search": 10000}}
                        ],
                    }
                ]
            }
        if operation == "minimum_campaign_bids":
            return {
                "bids": [
                    {
                        "nm_id": 2,
                        "bids": [
                            {"type": "search", "value": self.minimum, "currency": "RUB"}
                        ],
                    }
                ]
            }
        return {}

    def write(self, operation: str, payload: dict[str, object]) -> dict[str, Any]:
        self.calls.append(("write", operation, payload))
        return {}


async def plan(gateway, rows, cluster=False):
    async with create_connected_server_and_client_session(
        create_server(token="test", gateway=gateway), raise_exceptions=True
    ) as client:
        payload = {"bids": rows}
        if not cluster:
            payload["campaign_id"] = 1
        response = await client.call_tool(
            "wb_plan_update_cluster_bids" if cluster else "wb_plan_update_bids",
            {"payload": payload},
        )
        assert response.structuredContent is not None
        return response.structuredContent


@pytest.mark.anyio
async def test_below_minimum_refuses_without_a_write():
    gateway = BidGateway()
    result = await plan(
        gateway, [{"nm_id": 2, "bid_rub": 99.99, "placement": "search"}]
    )
    assert result["error"]["kind"] == "below_minimum_bid"
    assert result["rows"] == [
        {
            "campaign_id": 1,
            "nm_id": 2,
            "zone": "search",
            "min_rub": 100.0,
            "requested_rub": 99.99,
        }
    ]
    assert "confirmation_id" not in result
    assert all(call[0] == "read" for call in gateway.calls)


@pytest.mark.anyio
async def test_disabled_zone_refuses_before_minimum_request():
    gateway = BidGateway(enabled=False)
    result = await plan(gateway, [{"nm_id": 2, "bid_rub": 150, "placement": "search"}])
    assert result["error"]["kind"] == "zone_disabled"
    assert len(gateway.calls) == 1


@pytest.mark.anyio
async def test_campaign_bid_converts_exactly_to_kopecks():
    result = await plan(
        BidGateway(), [{"nm_id": 2, "bid_rub": 150.15, "placement": "search"}]
    )
    assert result["summary"]["payload"]["bids"][0]["bid_kopecks"] == 15015
    assert result["bid_rows"][0]["bid_rub"] == 150.15


@pytest.mark.anyio
async def test_missing_minimum_fails_closed():
    gateway = BidGateway(minimum=None)
    result = await plan(gateway, [{"nm_id": 2, "bid_rub": 150, "placement": "search"}])
    assert result["error"]["kind"] == "minimum_bid_unavailable"
    assert "confirmation_id" not in result


@pytest.mark.anyio
@pytest.mark.parametrize("value", [True, "150", 150.001])
async def test_invalid_ruble_precision_or_type_is_local(value):
    gateway = BidGateway()
    result = await plan(
        gateway, [{"nm_id": 2, "bid_rub": value, "placement": "search"}]
    )
    assert result["ok"] is False
    assert gateway.calls == []


@pytest.mark.anyio
async def test_cluster_bid_uses_same_ruble_input_and_minimum_guard():
    result = await plan(
        BidGateway(),
        [{"campaign_id": 1, "nm_id": 2, "norm_query": "chair", "bid_rub": 150}],
        cluster=True,
    )
    assert result["summary"]["payload"]["bids"][0]["bid_kopecks"] == 15000
    assert result["bid_rows"][0]["bid_kopecks"] == 15000


@pytest.mark.anyio
async def test_fractional_cluster_bid_converts_exactly():
    gateway = BidGateway()
    result = await plan(
        gateway,
        [{"campaign_id": 1, "nm_id": 2, "norm_query": "chair", "bid_rub": 150.15}],
        cluster=True,
    )
    assert result["summary"]["payload"]["bids"][0]["bid_kopecks"] == 15015


def test_cluster_readback_missing_bid_never_verifies():
    from wb_mcp.server import _verify_applied_cluster_bids

    gateway = BidGateway()
    result: Any = _verify_applied_cluster_bids(
        gateway,
        {
            "bids": [
                {
                    "campaign_id": 1,
                    "nm_id": 2,
                    "norm_query": "chair",
                    "bid_kopecks": 15000,
                }
            ]
        },
    )
    assert result["applied"] is False
    assert result["mismatched"][0]["actual_rub"] is None


def test_ruble_read_fields_preserve_original_wb_evidence():
    from wb_mcp.server import _bid_rubles

    result: Any = _bid_rubles(
        {
            "bids": [
                {"bid_kopecks": 15015, "norm_query": "chair"},
                {"type": "search", "value": 10000},
            ]
        }
    )
    assert result["bids"][0]["bid_rub"] == 150.15
    assert result["bids"][0]["bid_kopecks"] == 15015
    assert result["bids"][1]["min_rub"] == 100
