"""Ordered decision table and truthful public diagnosis data/actions."""

from datetime import date
from typing import Any

from wb_mcp.analytics import DiagnosePayload, diagnose
from wb_mcp.diagnosis import choose_verdict, protect_core


def facts(**overrides):
    return {
        "has_stats": True,
        "spend": 2000,
        "orders": 10,
        "age_days": 20,
        "status": 9,
        "days_left": 5,
        "search": True,
        "recommendations": True,
        "drr": 30,
        "previous_orders": 9,
        "multiplier_search": 1.2,
        "at_floor": False,
        "junk_share": 0,
        "junk_count": 0,
        "baskets": 30,
        "payment_type": "cpm",
        **overrides,
    }


def test_ordered_rules_every_row_and_first_match():
    cases = [
        ({"has_stats": False}, "no_data"),
        ({"orders": 0, "spend": 999}, "no_data"),
        ({"age_days": 6, "status": 11}, "too_young"),
        ({"status": 11, "days_left": 1}, "not_running"),
        ({"days_left": 1, "search": False, "recommendations": False}, "budget_low"),
        ({"search": False, "recommendations": False}, "dead"),
        ({"drr": 15}, "keep"),
        ({"drr": 25, "previous_orders": 9}, "keep"),
        ({"drr": 20, "previous_orders": 11}, "cut_bid"),
        (
            {"drr": 20, "previous_orders": 11, "multiplier_search": 1.15},
            "minus_clusters",
        ),
        ({"drr": 50, "junk_share": 0.15}, "minus_clusters"),
        ({"drr": 50, "junk_share": 0.149}, "cut_bid"),
        ({"drr": 30, "multiplier_search": 1, "at_floor": True}, "review_clusters"),
        ({"drr": 50.01, "junk_count": 1}, "cut_search"),
        ({"drr": 65.16, "search": False}, "pause"),
        (
            {
                "drr": 45,
                "orders": 2,
                "baskets": 20,
                "multiplier_search": 1.1,
                "search": False,
            },
            "card_problem",
        ),
        ({"drr": 30, "multiplier_search": 1.1, "payment_type": "cpc"}, "bid_only"),
    ]
    for change, expected in cases:
        verdict, reason = choose_verdict(facts(**change))
        assert verdict == expected, (change, verdict)
        assert reason["code"] and reason["evidence"]


def test_gaps_unknowns_and_equal_orders_never_invent_keep():
    for change in [
        {"age_days": None},
        {"status": None},
        {"days_left": None},
        {"drr": None},
        {"drr": 20, "previous_orders": None},
        {"drr": 20, "previous_orders": 10},
        {"junk_share": None},
        {"drr": 30, "multiplier_search": 1.1},
        {"drr": 60, "junk_count": None},
    ]:
        verdict, reason = choose_verdict(facts(**change))
        assert verdict == "no_data", change
        assert reason["code"]


def test_numeric_junk_never_overrides_product_core_or_synonyms():
    cards = {10: {"title": "Стеллаж книжный 5 полок", "subjectName": "Стеллажи"}}
    rows = [
        {"nm_id": 10, "norm_query": q, "junk": True}
        for q in ["стеллаж", "bookcase", "этажерка книжная", "чужой запрос"]
    ]
    result = protect_core(rows, cards)
    assert [r["junk"] for r in result] == [False, False, False, True]
    assert (
        protect_core([{"nm_id": 11, "norm_query": "неизвестно", "junk": True}], cards)[
            0
        ]["junk"]
        is None
    )


def mock_reader(
    *,
    created: str | None = "2026-01-01T10:00:00Z",
    search=False,
    status=9,
    spend=20042.73,
    orders=9,
    revenue=30757,
    baskets=62,
    budget=5780,
    current_bid=51200,
    previous_orders=8,
    payment="cpm",
    omit=None,
):
    calls = []

    def read(operation, payload) -> dict[str, Any]:
        calls.append((operation, payload))
        if operation == omit:
            return {
                "ok": False,
                "error": {
                    "kind": "token_scope",
                    "operation": operation,
                    "message": "Scope unavailable",
                },
            }
        if operation == "list_campaigns":
            return {
                "adverts": [
                    {
                        "id": 42002405,
                        "status": status,
                        "timestamps": {"created": created},
                        "settings": {
                            "name": "Actual WB campaign",
                            "payment_type": payment,
                            "placements": {"search": search, "recommendations": True},
                        },
                        "nm_settings": [
                            {
                                "nm_id": 10,
                                "bids_kopecks": {
                                    "search": current_bid,
                                    "recommendations": 20600,
                                },
                            }
                        ],
                    }
                ]
            }
        if operation == "campaign_stats":
            n = previous_orders if payload["date_to"] < date(2026, 11, 16) else orders
            return {
                "data": [
                    {
                        "advertId": 42002405,
                        "sum": spend,
                        "orders": n,
                        "sum_price": revenue,
                        "atbs": baskets,
                        "views": 80000,
                        "clicks": 2066,
                    }
                ]
            }
        if operation == "campaigns_budgets":
            return {
                "adverts": [{"advertId": 42002405, "currency": "RUB", "total": budget}]
            }
        if operation == "minimum_campaign_bids":
            assert payload["placement_types"] == ["search", "recommendation"]
            return {
                "bids": [
                    {
                        "nm_id": 10,
                        "bids": [
                            {"type": "search", "value": 51200},
                            {"type": "recommendation", "value": 19700},
                        ],
                    }
                ]
            }
        if operation == "search_cluster_stats":
            return {
                "items": [
                    {
                        "advertId": 42002405,
                        "nmId": 10,
                        "dailyStats": [
                            {
                                "stat": {
                                    "normQuery": q,
                                    "spend": amount,
                                    "orders": 0,
                                    "atbs": 0,
                                    "views": 100,
                                    "clicks": 2,
                                    "avgPosition": 60,
                                }
                            }
                            for q, amount in [("стеллаж", 300), ("чужой запрос", 200)]
                        ],
                    }
                ]
            }
        if operation == "list_cards":
            return {
                "cards": [
                    {"nmID": 10, "title": "Стеллаж книжный", "subjectName": "Стеллажи"}
                ]
            }
        if operation == "list_prices":
            return {"data": {"listGoods": []}}
        if operation == "item_rating":
            return {"data": {"items": []}}
        raise AssertionError(operation)

    return read, calls


def run(read, **payload):
    from unittest.mock import patch

    with patch("wb_mcp.diagnosis.closed_date", return_value=date(2026, 11, 22)):
        return diagnose(
            read,
            DiagnosePayload(
                campaign_id=42002405,
                date_from=date(2026, 11, 16),
                date_to=date(2026, 11, 22),
                **payload,
            ),
        )


def test_historical_pause_example_obeys_age_first_and_preserves_actual_evidence():
    read, calls = mock_reader(created="2026-11-18T09:00:00Z")
    result = run(read)
    assert result["verdict"] == "too_young"
    assert result["age_days"] == 5
    assert result["as_of"] == "2026-11-23"
    evidence = {r["code"]: r["evidence"] for r in result["reasons"]}
    assert evidence["campaign_too_young"]["decide_from"] == "2026-11-25"
    assert evidence["drr_above_target"]["drr"] == 65.16
    assert evidence["bid_at_floor"]["bid"] == evidence["bid_at_floor"]["min"] == 512
    assert evidence["cart_to_order_collapse"]["baskets"] == 62
    assert evidence["cart_to_order_collapse"]["orders"] == 9
    assert result["clusters"]["top"] == []
    assert result["suggested_actions"] == []
    assert "normquery только по поиску" in result["blockers"]
    assert not any(op == "search_cluster_stats" for op, _ in calls)


def test_mature_pause_example_and_profitable_high_confidence_example():
    read, _ = mock_reader()
    result = run(read)
    assert result["verdict"] == "pause"
    assert result["budget"]["days_left"] == 2.02
    assert result["suggested_actions"] == []
    read, _ = mock_reader(spend=1355, orders=20, revenue=10000)
    result = run(read)
    assert result["verdict"] == "keep"
    assert result["confidence"] == "high"
    assert result["metrics"]["drr"] == 13.55
    read, _ = mock_reader(
        created="2026-11-18T09:00:00Z", spend=1355, orders=20, revenue=10000
    )
    assert run(read)["verdict"] == "too_young"


def test_previous_window_and_search_share_are_exact_scoped_not_campaign_share():
    read, calls = mock_reader(
        search=True,
        spend=2000,
        orders=10,
        revenue=10000,
        previous_orders=11,
        current_bid=60000,
    )
    result = run(read)
    assert result["verdict"] == "cut_bid"
    windows = [p for op, p in calls if op == "campaign_stats"]
    assert windows[1]["date_from"] == date(2026, 11, 9)
    assert windows[1]["date_to"] == date(2026, 11, 15)
    assert all(p["campaign_ids"] == [42002405] for p in windows)
    assert result["previous_orders"] == 11
    assert result["clusters"]["junk_spend"] == 200
    assert result["clusters"]["junk_share"] == 0.4
    assert result["clusters"]["junk_share_denominator"] == 500
    assert result["clusters"]["top"][0]["junk"] is False
    action = result["suggested_actions"][0]
    assert action["tool"] == "wb_plan_update_bids"
    assert action["payload"]["bids"] == [
        {"nm_id": 10, "placement": "search", "bid_rub": 512}
    ]


def test_no_search_or_cpc_never_fetches_clusters_and_unsafe_minus_is_withheld():
    read, calls = mock_reader(search=True, spend=3500, orders=10, revenue=10000)
    result = run(read)
    assert result["verdict"] == "minus_clusters"
    assert result["minus_candidates"][0]["norm_query"] == "чужой запрос"
    assert result["suggested_actions"] == []
    assert any("нерелевантность" in b for b in result["blockers"])
    read, calls = mock_reader(
        search=True, payment="cpc", spend=3500, revenue=10000, current_bid=55000
    )
    result = run(read)
    assert result["verdict"] == "bid_only"
    assert not any(op == "search_cluster_stats" for op, _ in calls)


def test_missing_budget_or_creation_prevents_false_action_and_reason_stays_precise():
    read, _ = mock_reader(omit="campaigns_budgets")
    result = run(read)
    assert result["verdict"] == "no_data"
    assert result["budget"]["left"] is None
    assert result["missing"][0]["reasons"]["budget_left"]["kind"] == "token_scope"
    assert result["suggested_actions"] == []
    read, _ = mock_reader(created=None)
    result = run(read)
    assert result["age_days"] is None
    assert result["verdict"] == "no_data"


def test_public_mcp_diagnosis_exposes_dates_and_code_evidence_without_writes():
    import asyncio
    from unittest.mock import patch

    from mcp.shared.memory import create_connected_server_and_client_session

    from wb_mcp.server import create_server

    read, _ = mock_reader(created="2026-11-18T09:00:00Z")

    class Gateway:
        def read(self, operation, payload):
            return read(operation, payload)

        def write(self, operation, payload):
            raise AssertionError("Diagnosis must never write")

    async def check():
        with patch.dict("os.environ", {"WB_MCP_TOOLSET": "full"}):
            server = create_server(gateway=Gateway())
        async with create_connected_server_and_client_session(
            server, raise_exceptions=True
        ) as client:
            response = await client.call_tool(
                "wb_campaign_diagnose",
                {
                    "payload": {
                        "campaign_id": 42002405,
                        "date_from": "2026-11-16",
                        "date_to": "2026-11-22",
                    },
                    "detail": "compact",
                },
            )
            assert response.structuredContent is not None
            result = response.structuredContent
            assert result["verdict"] == "too_young"
            assert result["period"]["to"] == "2026-11-22"
            assert result["suggested_actions"] == []
            assert all(r["code"] for r in result["reasons"])

    with patch("wb_mcp.diagnosis.closed_date", return_value=date(2026, 11, 22)):
        asyncio.run(check())


def test_closed_date_validation_and_short_window_confidence():
    from datetime import timedelta

    from pydantic import ValidationError

    from wb_mcp.shaping import closed_date

    for invalid in [
        {"date_from": "2026-11-23", "date_to": "2026-11-22"},
        {"date_to": closed_date() + timedelta(days=1)},
        {"date_from": "2026-09-01", "date_to": "2026-11-22"},
    ]:
        try:
            DiagnosePayload(campaign_id=1, **invalid)
        except ValidationError:
            pass
        else:
            raise AssertionError("Invalid diagnosis window accepted")
    read, _ = mock_reader(spend=1355, orders=20, revenue=10000)
    from unittest.mock import patch

    with patch("wb_mcp.diagnosis.closed_date", return_value=date(2026, 11, 22)):
        result = diagnose(
            read,
            DiagnosePayload(
                campaign_id=42002405,
                date_from=date(2026, 11, 21),
                date_to=date(2026, 11, 22),
            ),
        )
    assert result["confidence"] == "low"


def test_threshold_boundaries_and_supported_action_schemas():
    cases = [
        ({"orders": 0, "spend": 1000, "age_days": 6}, "too_young"),
        ({"age_days": 7, "days_left": 1.5, "drr": 15}, "keep"),
        ({"drr": 25.000001, "junk_share": 0.15}, "minus_clusters"),
        (
            {"drr": 20, "previous_orders": 11, "multiplier_search": 1.150000001},
            "cut_bid",
        ),
        ({"drr": 50.000001, "junk_count": 1}, "cut_search"),
        (
            {
                "drr": 40,
                "orders": 2,
                "baskets": 20,
                "multiplier_search": 1.1,
                "search": False,
            },
            "no_data",
        ),
    ]
    for change, expected in cases:
        assert choose_verdict(facts(**change))[0] == expected
    read, _ = mock_reader(search=True)
    result = run(read)
    assert result["verdict"] == "cut_search"
    from wb_mcp.server import UpdateBidsPayload, UpdatePlacementsPayload

    action = result["suggested_actions"][0]
    assert action["tool"] == "wb_plan_update_placements"
    assert UpdatePlacementsPayload.model_validate(action["payload"])
    read, _ = mock_reader(
        search=True,
        spend=2000,
        orders=10,
        revenue=10000,
        previous_orders=11,
        current_bid=60000,
    )
    action = run(read)["suggested_actions"][0]
    assert UpdateBidsPayload.model_validate(action["payload"])

    def no_rec(operation, payload):
        response = read(operation, payload)
        if operation == "list_campaigns":
            response["adverts"][0]["settings"]["placements"]["recommendations"] = False
        if operation == "campaign_stats":
            response["data"][0].update(sum=20042.73, sum_price=30757)
        return response

    result = run(no_rec)
    assert result["verdict"] == "cut_search"
    assert result["suggested_actions"] == []
    assert any("обе зоны" in b for b in result["blockers"])


def test_zero_and_unknown_cluster_denominators_never_become_false_zero_share():
    for mode in ["zero", "missing"]:
        base, _ = mock_reader(search=True, spend=3500, revenue=10000)

        def read(operation, payload, _base=base, _mode=mode):
            response = _base(operation, payload)
            if operation == "search_cluster_stats":
                for day in response["items"][0]["dailyStats"]:
                    if _mode == "zero":
                        day["stat"]["spend"] = 0
                    else:
                        del day["stat"]["avgPosition"]
            return response

        result = run(read)
        assert result["clusters"]["junk_share"] is None
        assert result["verdict"] == "no_data"
    observed_read, _ = mock_reader()
    result = run(observed_read)
    assert result["metrics"]["ctr"] == 2.58
    assert result["funnel"] == {
        "open_rate": 2.58,
        "cart_rate": 3.0,
        "order_rate": 14.52,
    }
