import json
from datetime import date
from typing import Any

from wb_mcp.analytics import PortfolioPayload, budgets, card, portfolio, stocks_by_nm


def reader(operation, payload) -> dict[str, Any]:
    if operation == "list_campaigns":
        return {
            "adverts": [
                {
                    "id": 1,
                    "status": 9,
                    "timestamps": {"created": "2020-01-01T10:00:00Z"},
                    "settings": {
                        "payment_type": "cpm",
                        "placements": {"search": True, "recommendations": True},
                    },
                    "nm_settings": [
                        {
                            "nm_id": 10,
                            "bids_kopecks": {"search": 15000, "recommendations": 10000},
                        }
                    ],
                }
            ]
        }
    if operation == "campaign_stats":
        return {
            "data": [
                {
                    "advertId": 1,
                    "sum": 123.45,
                    "orders": 2,
                    "sum_price": 1000,
                    "clicks": 8,
                    "views": 100,
                }
            ]
        }
    if operation == "list_cards":
        return {"cards": [{"nmID": 10, "title": "Стеллаж", "subjectName": "Стеллажи"}]}
    if operation == "campaign_budget":
        return {"total": 246.9}
    if operation == "campaigns_budgets":
        return {
            "adverts": [
                {"advertId": i, "currency": "RUB", "total": 246.9}
                for i in payload["campaign_ids"]
            ]
        }
    if operation == "minimum_campaign_bids":
        return {"bids": [{"nm_id": 10, "bids": [{"type": "search", "value": 10000}]}]}
    raise AssertionError(operation)


def test_portfolio_money_is_not_rounded_to_whole_rubles():
    result = portfolio(
        reader,
        PortfolioPayload(date_from=date(2026, 11, 16), date_to=date(2026, 11, 22)),
    )
    row = result["campaigns"][0]
    assert row["spend"] == 123.45
    assert row["drr"] == 12.35
    assert row["bid_search"] == 150
    assert row["min_bid_search"] == 100
    assert row["multiplier"] == 1.5
    assert row["days_left"] == 14
    assert result["totals"]["spend"] == 123.45
    assert len(json.dumps(result).encode()) < 4096


def test_absent_metrics_are_null_and_totals_do_not_claim_completeness():
    def missing(operation, payload):
        return (
            {"data": []}
            if operation == "campaign_stats"
            else reader(operation, payload)
        )

    result = portfolio(missing, PortfolioPayload())
    assert result["campaigns"][0]["spend"] is None
    assert result["totals"]["spend"] is None
    assert result["missing"]


def test_budget_batch_is_scoped_and_limit_is_validated():
    calls = []

    def read(operation, payload):
        calls.extend(payload["campaign_ids"])
        return {
            "adverts": [
                {"advertId": i, "currency": "RUB", "total": i}
                for i in payload["campaign_ids"]
            ]
        }

    assert [r["campaign_id"] for r in budgets(read, [9, 3])["budgets"]] == [9, 3]
    assert calls == [9, 3]


def test_card_and_stocks_resolve_exact_nm_and_fbs_warehouse():
    calls = []

    def read(operation, payload):
        calls.append((operation, payload))
        if operation == "list_cards":
            return {
                "cards": [
                    {"nmID": 999, "title": "Wrong"},
                    {"nmID": 10, "title": "Right", "sizes": [{"chrtID": 20}]},
                ]
            }
        if operation == "list_prices":
            return {
                "data": {
                    "listGoods": [
                        {
                            "nmID": 10,
                            "sizes": [{"price": 100, "discountedPrice": 75}],
                            "discount": 25,
                        }
                    ]
                }
            }
        if operation == "list_warehouses":
            return {
                "data": [
                    {"id": 1, "name": "DBS", "deliveryType": 2},
                    {"id": 2, "name": "FBS", "deliveryType": 1},
                ]
            }
        if operation == "item_rating":
            return {
                "ok": False,
                "error": {"kind": "token_scope", "message": "Analytics not allowed"},
            }
        if operation == "get_stocks":
            assert payload == {"warehouse_id": 2, "chrt_ids": [20]}
            return {"stocks": [{"chrtId": 20, "amount": 5}]}
        raise AssertionError(operation)

    result = card(read, 10)
    assert result["title"] == "Right"
    assert result["price"] == 75
    assert result["rating"] is None
    result = stocks_by_nm(read, [10], None)
    assert result["stocks"][0]["amount"] == 5
    assert result["warehouses"][0]["id"] == 2


def test_portfolio_nine_campaigns_stays_below_four_kib():
    def nine(operation, payload):
        if operation == "list_campaigns":
            advert = reader(operation, payload)["adverts"][0]
            return {"adverts": [{**advert, "id": i} for i in range(1, 10)]}
        if operation == "campaign_stats":
            stat = reader(operation, payload)["data"][0]
            return {"data": [{**stat, "advertId": i} for i in range(1, 10)]}
        return reader(operation, payload)

    result = portfolio(nine, PortfolioPayload())
    assert result["totals"]["spend"] == 1111.05
    assert len(json.dumps(result, separators=(",", ":")).encode()) <= 4096


def test_diagnose_budget_priority_precedes_profitable_cluster_candidates():
    from wb_mcp.analytics import DiagnosePayload, diagnose

    def evidence(operation, payload):
        if operation == "campaign_stats":
            return {
                "data": [
                    {
                        "advertId": 1,
                        "sum": 1500,
                        "orders": 10,
                        "sum_price": 15000,
                        "clicks": 80,
                        "views": 1000,
                    }
                ]
            }
        if operation == "search_cluster_stats":
            return {
                "items": [
                    {
                        "advertId": 1,
                        "nmId": 10,
                        "dailyStats": [
                            {
                                "stat": {
                                    "normQuery": "waste",
                                    "spend": 600,
                                    "orders": 0,
                                    "atbs": 0,
                                    "views": 100,
                                    "clicks": 20,
                                    "avgPosition": 60,
                                }
                            }
                        ],
                    }
                ]
            }
        return reader(operation, payload)

    result = diagnose(evidence, DiagnosePayload(campaign_id=1))
    assert result["verdict"] == "budget_low"
    assert result["minus_candidates"][0]["norm_query"] == "waste"
    assert result["minus_candidates"][0]["avg_pos"] == 60
    assert result["clusters"]["junk_share_denominator"] == 600
    assert result["metrics"]["drr"] == 10
    assert all(r["code"] and r["evidence"] for r in result["reasons"])


def test_date_and_batch_trust_boundaries():
    from pydantic import ValidationError

    from wb_mcp.analytics import IDsPayload

    for make in [
        lambda: IDsPayload(ids=list(range(1, 52))),
        lambda: IDsPayload(ids=[False]),
        lambda: PortfolioPayload(
            date_from=date(2026, 11, 22), date_to=date(2026, 11, 16)
        ),
    ]:
        try:
            make()
        except ValidationError:
            pass
        else:
            raise AssertionError("Invalid input accepted")


def test_public_composites_have_scoped_validated_mcp_inputs(monkeypatch):
    import asyncio

    from mcp.shared.memory import create_connected_server_and_client_session

    from wb_mcp.server import create_server

    monkeypatch.setenv("WB_MCP_TOOLSET", "full")

    class Gateway:
        def read(self, operation, payload):
            return reader(operation, payload)

        def write(self, operation, payload):
            raise AssertionError("Read-only composite attempted a write")

    async def check():
        async with create_connected_server_and_client_session(
            create_server(gateway=Gateway()), raise_exceptions=True
        ) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert "wb_portfolio_overview" in tools
            result = await client.call_tool(
                "wb_get_campaigns_budgets", {"payload": {"ids": [1]}}
            )
            assert result.structuredContent is not None
            assert result.structuredContent["budgets"][0]["budget_left"] == 246.9
            invalid = await client.call_tool(
                "wb_get_campaigns_budgets", {"payload": {"ids": list(range(1, 52))}}
            )
            assert invalid.structuredContent is not None
            assert invalid.structuredContent["ok"] is False

    asyncio.run(check())


def test_forecast_keeps_paused_campaigns_from_spending_and_propagates_unknowns():
    from wb_mcp.analytics import ForecastPayload, forecast

    def paused(operation, payload):
        response = reader(operation, payload)
        if operation == "list_campaigns":
            response["adverts"][0]["status"] = 11
        return response

    result = forecast(paused, ForecastPayload(days=7, campaign_ids=[1]))
    assert result["campaigns"][0]["daily_spend"] == 17.64
    assert result["campaigns"][0]["forecast_spend"] == 0
    assert result["campaigns"][0]["days_to_zero"] is None

    def missing(operation, payload):
        return (
            {"data": []}
            if operation == "campaign_stats"
            else reader(operation, payload)
        )

    result = forecast(missing, ForecastPayload())
    assert result["totals"]["forecast_spend"] is None


def test_budget_failure_reason_survives_portfolio_and_diagnosis():
    from wb_mcp.analytics import DiagnosePayload, diagnose

    error = {
        "kind": "deprecated_on_wb",
        "operation": "campaigns_budgets",
        "message": "method deprecated",
    }

    def failed(operation, payload):
        if operation == "campaigns_budgets":
            return {"ok": False, "error": error}
        if operation == "search_cluster_stats":
            return {"items": []}
        return reader(operation, payload)

    result = portfolio(failed, PortfolioPayload())
    assert result["missing"][0]["reasons"]["budget_left"] == error
    assert result["totals"]["budget_left"] is None
    diagnosis = diagnose(failed, DiagnosePayload(campaign_id=1))
    assert diagnosis["missing"][0]["reasons"]["budget_left"] == error


def test_unconfirmed_listing_and_missing_requested_campaign_do_not_mean_zero_totals():
    result = portfolio(lambda op, p: {}, PortfolioPayload())
    assert result["ok"] is False
    assert result["totals"]["spend"] is None
    result = portfolio(
        lambda op, p: {"adverts": []}, PortfolioPayload(campaign_ids=[1])
    )
    assert result["totals"]["spend"] is None
    assert result["missing_campaign_ids"] == [1]


def test_portfolio_scope_limit_fails_before_slow_requests():
    calls = []

    def many(operation, payload):
        calls.append(operation)
        return {"adverts": [{"id": i} for i in range(60)]}

    result = portfolio(many, PortfolioPayload())
    assert result["error"]["kind"] == "portfolio_scope_limit"
    assert result["error"]["requested"] == 60
    assert len(result["available_campaign_ids"]) == 60
    assert calls == ["list_campaigns"]


def test_minimum_requires_exact_payment_and_bounded_products_without_guessing():
    from wb_mcp.analytics import _minimum

    def never(operation, payload):
        raise AssertionError("Invalid/unbounded minimum lookup reached WB")

    for advert in [
        {"id": 1, "nm_settings": [{"nm_id": 10}]},
        {
            "id": 1,
            "settings": {"payment_type": "cpm"},
            "nm_settings": [{"nm_id": i} for i in range(1, 52)],
        },
    ]:
        result, reason = _minimum(never, advert)
        assert result == {}
        assert reason["kind"] == "minimum_scope_unavailable"


def test_card_rating_uses_exact_feedback_current_and_never_labels_period_growth_as_total():
    def report(operation, payload):
        if operation == "list_cards":
            return {"cards": [{"nmID": 10, "title": "Card"}]}
        if operation == "list_prices":
            return {"data": {"listGoods": []}}
        if operation == "item_rating":
            assert payload["nm_id"] == 10
            return {
                "data": {
                    "items": [
                        {"nmId": 99, "feedbackRating": {"current": 1}},
                        {
                            "nmId": 10,
                            "rating": 10,
                            "feedbackRating": {"current": 4.8, "dynamics": 0.9},
                            "feedbackCount": {"current": 17, "dynamics": 80},
                        },
                    ]
                }
            }
        raise AssertionError(operation)

    result = card(report, 10)
    assert result["rating"] == 4.8
    assert result["feedbacks"] is None
    assert result["feedbacks_period"]["count"] == 17
    assert result["rating_reason"] is None
