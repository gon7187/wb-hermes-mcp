"""Forecast selection ranks the complete eligible portfolio, not its first page."""

from typing import Any

from wb_mcp.analytics import ForecastPayload, forecast


class PortfolioReader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.missing_budget: set[int] = set()
        self.missing_stats: set[int] = set()

    def __call__(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((operation, payload))
        if operation == "list_campaigns":
            ids = payload.get("campaign_ids", range(1, 119))
            return {
                "adverts": [{"id": i, "status": 9 if i <= 110 else 11} for i in ids]
            }
        ids = payload["campaign_ids"]
        assert len(ids) <= 50
        if operation == "campaigns_budgets":
            return {
                "adverts": [
                    {
                        "advertId": i,
                        "currency": "RUB",
                        "total": 0
                        if i <= 5
                        else (
                            (111 - i) * 10
                            if i >= 105
                            else (107 - i) * 100
                            if i >= 101
                            else 10000 + i
                        ),
                    }
                    for i in ids
                    if i not in self.missing_budget
                ]
            }
        if operation == "campaign_stats":
            return {
                "data": [
                    {"advertId": i, "sum": 700}
                    for i in ids
                    if i not in self.missing_stats
                ]
            }
        raise AssertionError(f"Forecast must not call {operation}")


def test_default_forecast_ranks_beyond_first_nine_and_totals_cover_all_eligible() -> (
    None
):
    read = PortfolioReader()
    result = forecast(read, ForecastPayload())
    assert result["scope_applied"] == "active_with_budget"
    assert result["eligible_count"] == 105
    assert result["ranking_complete"] is True
    assert result["returned_count"] == 9
    assert result["skipped_count"] == 109
    assert [row["campaign_id"] for row in result["campaigns"]] == list(
        range(110, 101, -1)
    )
    assert result["totals"]["daily_spend"] == 10500
    assert result["totals"]["days_to_zero_min"] == 0.1
    assert result["totals"]["campaigns_below_2_days"] == 6
    assert result["totals"]["campaigns_below_7_days"] == 10
    assert result["totals_scope"] == "all_eligible_campaigns"
    assert len([op for op, _ in read.calls if op == "campaign_stats"]) == 3
    assert len([op for op, _ in read.calls if op == "campaigns_budgets"]) == 3
    assert all(
        len(p["campaign_ids"]) <= 50 for op, p in read.calls if op != "list_campaigns"
    )
    assert result["skipped_reason"] == {
        "status_not_active": 8,
        "budget_not_positive": 5,
        "outside_top_9": 96,
    }


def test_all_scope_fails_before_budget_stats_or_minimum_requests() -> None:
    read = PortfolioReader()
    result = forecast(read, ForecastPayload(scope="all"))
    assert result["error"]["kind"] == "forecast_scope_limit"
    assert result["error"]["requested"] == 118
    assert [operation for operation, _ in read.calls] == ["list_campaigns"]
    assert "active_with_budget" in result["error"]["message"]


def test_explicit_ids_override_scope_and_keep_paused_projection_zero() -> None:
    read = PortfolioReader()
    result = forecast(
        read, ForecastPayload(scope="active_with_budget", campaign_ids=[111, 110])
    )
    assert result["scope_applied"] == "campaign_ids"
    rows = {row["campaign_id"]: row for row in result["campaigns"]}
    assert set(rows) == {111, 110}
    assert rows[111]["daily_spend"] == 100
    assert rows[111]["forecast_spend"] == 0
    assert rows[111]["days_to_zero"] is None
    assert result["eligible_count"] == 2
    assert result["totals"]["campaigns_below_2_days"] == 1


def test_missing_evidence_cannot_become_zero_or_a_global_shortlist() -> None:
    read = PortfolioReader()
    read.missing_stats = {110}
    read.missing_budget = {6}
    result = forecast(read, ForecastPayload())
    assert result["ranking_complete"] is False
    assert result["totals"]["daily_spend"] is None
    assert result["totals"]["days_to_zero_min"] is None
    assert result["totals"]["campaigns_below_2_days"] is None
    assert result["eligible_count_exact"] is False
    assert result["selection_scope"] == "evaluated_campaigns_only"
    assert {row["campaign_id"] for row in result["missing"]} >= {6, 110}


def test_unconfirmed_listing_does_not_report_zero_budget_or_spending() -> None:
    result = forecast(lambda op, p: {}, ForecastPayload())
    assert result["ok"] is False
    assert result["totals"]["daily_spend"] is None
    assert result["totals"]["budget_left"] is None


def test_observation_budget_stops_later_batches_without_faking_global_ranking() -> None:
    from wb_mcp import analytics

    clock = [0.0]
    original = analytics.monotonic
    analytics.monotonic = lambda: clock[0]
    read = PortfolioReader()

    def delayed(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = read(operation, payload)
        if operation == "campaigns_budgets":
            clock[0] += 51
        return response

    try:
        result = forecast(analytics.bounded_reader(delayed), ForecastPayload())
    finally:
        analytics.monotonic = original
    assert [operation for operation, _ in read.calls] == [
        "list_campaigns",
        "campaigns_budgets",
    ]
    assert result["ranking_complete"] is False
    assert result["totals"]["days_to_zero_min"] is None
    assert result["coverage"]["statistics_confirmed"] == 0
    assert result["coverage"]["eligibility_unknown"] == 60


def test_public_composite_uses_bounded_once_reads_with_shared_remaining_budget() -> (
    None
):
    import asyncio

    from wb_mcp import analytics
    from wb_mcp.server import create_server

    class Gateway:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def read(self, operation, payload):
            raise AssertionError("Composite used unbounded retrying read")

        def read_once(self, operation, payload, timeout_sec):
            self.timeouts.append(timeout_sec)
            clock[0] += 5
            return {
                "list_campaigns": {"adverts": [{"id": 1, "status": 9}]},
                "campaigns_budgets": {
                    "adverts": [{"advertId": 1, "currency": "RUB", "total": 100}]
                },
                "campaign_stats": {"data": [{"advertId": 1, "sum": 700}]},
            }[operation]

        def write(self, operation, payload):
            raise AssertionError("Forecast wrote to WB")

    original = analytics.monotonic
    clock = [0.0]
    analytics.monotonic = lambda: clock[0]
    gateway = Gateway()
    try:
        result = asyncio.run(
            create_server(gateway=gateway).call_tool("wb_spend_forecast", {})
        )
    finally:
        analytics.monotonic = original
    assert isinstance(result, tuple)
    assert isinstance(result[1], dict)
    assert result[1]["campaigns"][0]["days_left"] == 1
    assert gateway.timeouts == [50, 45, 40]


def test_ranking_and_thresholds_use_exact_depletion_before_display_rounding() -> None:
    def read(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        if operation == "list_campaigns":
            return {"adverts": [{"id": i, "status": 9} for i in (1, 2, 3)]}
        if operation == "campaigns_budgets":
            return {
                "adverts": [
                    {"advertId": i, "currency": "RUB", "total": value}
                    for i, value in ((1, 200.01), (2, 199.99), (3, 699.99))
                ]
            }
        if operation == "campaign_stats":
            return {"data": [{"advertId": i, "sum": 700} for i in (1, 2, 3)]}
        raise AssertionError(operation)

    result = forecast(read, ForecastPayload())
    assert [row["campaign_id"] for row in result["campaigns"]] == [2, 1, 3]
    assert (
        result["campaigns"][0]["days_left"] == result["campaigns"][1]["days_left"] == 2
    )
    assert result["totals"]["campaigns_below_2_days"] == 1
    assert result["totals"]["campaigns_below_7_days"] == 3
