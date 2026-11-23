"""Read-only, scoped composites over the existing WB gateway operations."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from .shaping import aggregate_clusters, closed_date

Reader = Callable[[str, dict[str, Any]], dict[str, Any]]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PortfolioPayload(Input):
    date_to: date = Field(default_factory=closed_date)
    date_from: date | None = None
    campaign_ids: list[StrictInt] | None = Field(
        default=None, min_length=1, max_length=50
    )

    @model_validator(mode="after")
    def window(self):
        self.date_from = self.date_from or self.date_to - timedelta(days=6)
        if self.date_from > self.date_to or self.date_to > closed_date():
            raise ValueError("Use a closed date window ending no later than yesterday")
        if (self.date_to - self.date_from).days >= 31:
            raise ValueError("Date window must not exceed 31 days")
        if self.campaign_ids and any(i <= 0 for i in self.campaign_ids):
            raise ValueError("campaign_ids must be positive")
        return self


class IDsPayload(Input):
    ids: list[StrictInt] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def positive(self):
        if any(i <= 0 for i in self.ids):
            raise ValueError("ids must be positive")
        return self


class DiagnosePayload(Input):
    campaign_id: StrictInt = Field(gt=0)
    days: StrictInt = Field(default=7, ge=1, le=31)


class ForecastPayload(Input):
    scope: Literal["active_with_budget", "all"] = "active_with_budget"
    days: StrictInt = Field(default=7, ge=1, le=31)
    campaign_ids: list[StrictInt] | None = Field(
        default=None, min_length=1, max_length=50
    )

    @model_validator(mode="after")
    def positive(self):
        if self.campaign_ids and any(i <= 0 for i in self.campaign_ids):
            raise ValueError("campaign_ids must be positive")
        return self


class CardPayload(Input):
    nm_id: StrictInt = Field(gt=0)


class StockPayload(Input):
    nm_ids: list[StrictInt] = Field(min_length=1, max_length=50)
    warehouse: StrictInt | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def positive(self):
        if any(i <= 0 for i in self.nm_ids):
            raise ValueError("nm_ids must be positive")
        return self


def number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) else None


def ratio(a: Any, b: Any, scale: float = 1) -> float | None:
    return round(a / b * scale, 2) if a is not None and b and b > 0 else None


def total(rows: list[dict[str, Any]], key: str) -> float | None:
    values = [number(row.get(key)) for row in rows]
    return (
        round(sum(v for v in values if v is not None), 2)
        if all(v is not None for v in values)
        else None
    )


def stamp() -> dict[str, Any]:
    return {
        "closed_through": str(closed_date()),
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def budgets(read: Reader, ids: list[int]) -> dict[str, Any]:
    ids = list(dict.fromkeys(ids))
    response = (
        read("campaigns_budgets", {"campaign_ids": ids}) if ids else {"adverts": []}
    )
    found = {r.get("advertId"): r for r in response.get("adverts") or []}
    rows = []
    for campaign_id in ids:
        observed = found.get(campaign_id, {})
        currency = observed.get("currency")
        value = number(observed.get("total")) if currency == "RUB" else None
        row = {"campaign_id": campaign_id, "budget_left": value}
        if value is None:
            row["reason"] = response.get("error") or {
                "kind": "budget_unavailable",
                "message": "WB omitted campaign budget/total"
                if not observed or currency == "RUB"
                else "WB currency missing or not RUB",
                "currency": currency,
                "source": "/api/advert/v2/budget",
            }
        rows.append(row)
    return {
        **stamp(),
        "budgets": rows,
        "source": "POST /api/advert/v2/budget adverts[].total; base currency RUB",
    }


def _minimum(read: Reader, advert: dict[str, Any]) -> tuple[dict[int, float], Any]:
    nms = list(
        dict.fromkeys(
            n["nm_id"]
            for n in advert.get("nm_settings", [])
            if isinstance(n.get("nm_id"), int)
        )
    )
    payment = advert.get("settings", {}).get("payment_type")
    if not nms or len(nms) > 50 or payment not in {"cpm", "cpc"}:
        return {}, {
            "kind": "minimum_scope_unavailable",
            "source": "minimum_campaign_bids",
            "message": "Requires 1..50 product IDs and explicit WB payment_type cpm/cpc; not guessed or truncated",
            "product_count": len(nms),
            "payment_type": payment,
        }
    response = read(
        "minimum_campaign_bids",
        {
            "campaign_id": advert["id"],
            "nm_ids": nms,
            "payment_type": payment,
            "placement_types": ["search"],
        },
    )
    result = {}
    for row in response.get("bids") or []:
        for bid in row.get("bids") or []:
            if bid.get("type") == "search" and number(bid.get("value")) is not None:
                result[row.get("nm_id")] = bid["value"] / 100
    return result, response.get("error") or (
        {
            "kind": "minimum_missing",
            "source": "minimum_campaign_bids",
            "message": "WB omitted one or more requested product minimums",
        }
        if any(n not in result for n in nms)
        else None
    )


def _uniform(values: list[Any]) -> Any:
    return (
        values[0]
        if values and None not in values and all(v == values[0] for v in values)
        else None
    )


def portfolio(read: Reader, payload: PortfolioPayload) -> dict[str, Any]:
    listing = (
        {"campaign_ids": payload.campaign_ids}
        if payload.campaign_ids
        else {"statuses": [9, 11]}
    )
    response = read("list_campaigns", listing)
    if (
        not isinstance(response.get("adverts"), list)
        and response.get("ok") is not False
    ):
        response = {
            "ok": False,
            "error": {
                "kind": "campaign_listing_unconfirmed",
                "operation": "list_campaigns",
                "message": "WB response omitted adverts; portfolio empty state is unconfirmed",
            },
        }
    if response.get("ok") is False:
        return {
            **stamp(),
            **response,
            "totals": {
                k: None
                for k in ("spend", "orders", "revenue", "clicks", "budget_left", "drr")
            },
        }
    adverts = [
        a
        for a in response.get("adverts", [])
        if isinstance(a.get("id"), int)
        and (payload.campaign_ids is None or a["id"] in payload.campaign_ids)
    ]
    ids = list(dict.fromkeys(a["id"] for a in adverts))
    if len(ids) > 9:
        return {
            **stamp(),
            "ok": False,
            "error": {
                "kind": "portfolio_scope_limit",
                "limit": 9,
                "requested": len(ids),
                "message": "Scope campaign_ids to at most 9 campaigns per call: minimum-bids pacing is 3s/campaign plus shared fullstats pacing; 60s MCP deadline",
            },
            "available_campaign_ids": ids,
            "totals": {
                k: None
                for k in ("spend", "orders", "revenue", "clicks", "budget_left", "drr")
            },
        }
    stats = {}
    stats_error = None
    for start in range(0, len(ids), 50):
        response = read(
            "campaign_stats",
            {
                "campaign_ids": ids[start : start + 50],
                "date_from": payload.date_from,
                "date_to": payload.date_to,
            },
        )
        stats_error = response.get("error") or (
            {
                "kind": "stats_missing",
                "source": "campaign_stats",
                "message": "WB omitted statistics data",
            }
            if "data" not in response
            else None
        )
        stats.update(
            {
                r["advertId"]: r
                for r in response.get("data") or []
                if r.get("advertId") in ids
            }
        )
    budget_rows = {r["campaign_id"]: r for r in budgets(read, ids)["budgets"]}
    budget_map = {i: r["budget_left"] for i, r in budget_rows.items()}
    rows, missing = [], []
    assert payload.date_from is not None
    count_days = (payload.date_to - payload.date_from).days + 1
    for advert in adverts:
        campaign_id = advert["id"]
        stat = stats.get(campaign_id, {})
        spend, orders, revenue, clicks, views = [
            number(stat.get(k))
            for k in ("sum", "orders", "sum_price", "clicks", "views")
        ]
        nm_settings = advert.get("nm_settings", [])
        min_bids, minimum_error = _minimum(read, advert)
        search = _uniform(
            [
                ratio((n.get("bids_kopecks") or {}).get("search"), 100)
                for n in nm_settings
            ]
        )
        rec = _uniform(
            [
                ratio((n.get("bids_kopecks") or {}).get("recommendations"), 100)
                for n in nm_settings
            ]
        )
        minimum = _uniform([min_bids.get(n.get("nm_id")) for n in nm_settings])
        multipliers = [
            ratio(
                ratio((n.get("bids_kopecks") or {}).get("search"), 100),
                min_bids.get(n.get("nm_id")),
            )
            for n in nm_settings
        ]
        row = {
            "campaign_id": campaign_id,
            "spend": spend,
            "orders": orders,
            "revenue": revenue,
            "drr": ratio(spend, revenue, 100),
            "clicks": clicks,
            "ctr": ratio(clicks, views, 100),
            "cpo": ratio(spend, orders),
            "budget_left": budget_map.get(campaign_id),
            "days_left": ratio(
                budget_map.get(campaign_id),
                spend / count_days if spend is not None else None,
            ),
            "status": advert.get("status"),
            "bid_search": search,
            "bid_rec": rec,
            "min_bid_search": minimum,
            "multiplier": _uniform(multipliers),
            "placements": advert.get("settings", {}).get("placements"),
        }
        rows.append(row)
        absent = [k for k, v in row.items() if v is None]
        if absent:
            reasons = {}
            if budget_rows.get(campaign_id, {}).get("reason"):
                reasons["budget_left"] = budget_rows[campaign_id]["reason"]
            if stats_error or not stat:
                reasons["statistics"] = stats_error or {
                    "kind": "stats_missing",
                    "source": "campaign_stats",
                    "message": "WB omitted this campaign statistics",
                }
            if minimum_error:
                reasons["min_bid_search"] = minimum_error
            missing.append(
                {"campaign_id": campaign_id, "fields": absent, "reasons": reasons}
            )
    totals = {
        k: total(rows, k)
        for k in ("spend", "orders", "revenue", "clicks", "budget_left")
    }
    if any(i not in ids for i in payload.campaign_ids or []):
        totals = {k: None for k in totals}
    totals["drr"] = ratio(totals["spend"], totals["revenue"], 100)
    return {
        **stamp(),
        "closed_through": str(payload.date_to),
        "period": [str(payload.date_from), str(payload.date_to)],
        "campaigns": rows,
        "totals": totals,
        "missing": missing,
        "missing_campaign_ids": [i for i in payload.campaign_ids or [] if i not in ids],
        "null_reason": "WB field missing, divisor zero, or multiple product bids differ; incomplete totals are null",
        "source": "fullstats sum/orders/sum_price/clicks/views; budget.total; adverts; minimum-bids (kopecks / 100)",
    }


def _card_content(read: Reader, nm_id: int) -> dict[str, Any]:
    response = read(
        "list_cards",
        {
            "settings": {
                "cursor": {"limit": 100},
                "filter": {"textSearch": str(nm_id), "withPhoto": -1},
            }
        },
    )
    found = next((c for c in response.get("cards", []) if c.get("nmID") == nm_id), None)
    if found is None:
        return {
            **stamp(),
            "nm_id": nm_id,
            "card": None,
            "reason": response.get("error")
            or "WB content lookup did not return this exact nmID",
        }
    return found


def card(read: Reader, nm_id: int) -> dict[str, Any]:
    found = _card_content(read, nm_id)
    if found.get("card", True) is None:
        return found
    prices = read("list_prices", {"limit": 100, "filter_nm_id": nm_id})
    price = next(
        (
            p
            for p in prices.get("data", {}).get("listGoods", [])
            if p.get("nmID") == nm_id
        ),
        {},
    )
    sizes = price.get("sizes", [])
    end = closed_date()
    begin = end - timedelta(days=6)
    report = read("item_rating", {"nm_id": nm_id, "date_from": begin, "date_to": end})
    rating_item = next(
        (r for r in report.get("data", {}).get("items", []) if r.get("nmId") == nm_id),
        {},
    )
    rating = number((rating_item.get("feedbackRating") or {}).get("current"))
    feedback_increase = number((rating_item.get("feedbackCount") or {}).get("current"))
    rating_reason = report.get("error") or (
        "WB omitted this nmId or feedbackRating.current" if rating is None else None
    )
    return {
        **stamp(),
        "nm_id": nm_id,
        **{
            key: found.get(key)
            for key in ("title", "subjectName", "brand", "vendorCode", "sizes")
        },
        "price": _uniform([p.get("discountedPrice") for p in sizes]),
        "retailPrice": _uniform([p.get("price") for p in sizes]),
        "discount": price.get("discount"),
        "prices_by_size": sizes,
        "rating": rating,
        "feedbacks": None,
        "rating_reason": rating_reason,
        "feedbacks_reason": "WB report feedbackCount.current is increase over selected period, not lifetime feedback count",
        "feedbacks_period": {
            "count": feedback_increase,
            "date_from": str(begin),
            "date_to": str(end),
            "meaning": "increase in evaluations during selected period",
        },
        "rating_source": "POST /api/analytics/v2/item-rating data.items[nmId].feedbackRating.current; hourly update; dynamics ignored",
        "null_reason": "WB content/prices omitted field; scalar price is null when sizes differ; rating unavailable if analytics access/token/report unavailable; lifetime feedback count unavailable",
        "source": "content cards exact nmID; prices listGoods exact nmID (RUB)",
    }


def warehouses(read: Reader) -> dict[str, Any]:
    response = read("list_warehouses", {})
    raw = response.get("data", response.get("warehouses", []))
    return {
        **stamp(),
        "warehouses": [
            {
                "id": r.get("id"),
                "name": r.get("name"),
                "office": r.get("officeId", r.get("office_id")),
                "delivery_type": r.get("deliveryType", r.get("delivery_type")),
            }
            for r in raw
        ],
        "error": response.get("error"),
        "source": "seller warehouses; delivery_type=1 FBS; null means WB omitted field",
    }


def stocks_by_nm(
    read: Reader, nm_ids: list[int], warehouse: int | None
) -> dict[str, Any]:
    listed = warehouses(read)
    available = listed["warehouses"]
    selected = (
        next((w for w in available if w["id"] == warehouse), None)
        if warehouse
        else next((w for w in available if w["delivery_type"] == 1), None)
    )
    if selected is None:
        return {
            **stamp(),
            "stocks": [],
            "warehouses": available,
            "reason": "Requested warehouse not found"
            if warehouse
            else "WB did not identify an FBS warehouse; specify warehouse explicitly",
        }
    rows, missing = [], []
    for nm_id in dict.fromkeys(nm_ids):
        found = _card_content(read, nm_id)
        chrt_ids = [
            s["chrtID"]
            for s in found.get("sizes") or []
            if isinstance(s.get("chrtID"), int)
        ]
        if not chrt_ids:
            missing.append({"nm_id": nm_id, "reason": "WB card has no chrtID"})
            continue
        response = read(
            "get_stocks", {"warehouse_id": selected["id"], "chrt_ids": chrt_ids}
        )
        amounts = {
            r.get("chrtId"): number(r.get("amount"))
            for r in response.get("stocks", [])
            if r.get("chrtId") in chrt_ids
        }
        for chrt_id in chrt_ids:
            rows.append(
                {
                    "nm_id": nm_id,
                    "chrt_id": chrt_id,
                    "warehouse_id": selected["id"],
                    "amount": amounts.get(chrt_id),
                }
            )
            if amounts.get(chrt_id) is None:
                missing.append(
                    {
                        "nm_id": nm_id,
                        "chrt_id": chrt_id,
                        "reason": response.get("error") or "WB stock field missing",
                    }
                )
    return {
        **stamp(),
        "stocks": rows,
        "warehouses": [selected],
        "missing": missing,
        "source": "content cards chrtID -> seller warehouse stocks; default warehouse selection FBS",
    }


def forecast(read: Reader, payload: ForecastPayload) -> dict[str, Any]:
    from .forecast import forecast as build_forecast

    return build_forecast(read, payload)


def diagnose(read: Reader, payload: DiagnosePayload) -> dict[str, Any]:
    end = closed_date()
    adverts = []

    def observe(operation, arguments):
        response = read(operation, arguments)
        if operation == "list_campaigns":
            adverts.extend(response.get("adverts", []))
        return response

    overview = portfolio(
        observe,
        PortfolioPayload(
            date_from=end - timedelta(days=payload.days - 1),
            date_to=end,
            campaign_ids=[payload.campaign_id],
        ),
    )
    rows = overview.get("campaigns", [])
    if not rows:
        return {
            **stamp(),
            "campaign_id": payload.campaign_id,
            "verdict": "no_data",
            "reasons": ["WB did not return this campaign"],
            "error": overview.get("error"),
        }
    row = rows[0]
    # shortcut: zone revenue cannot be measured by fullstats; report campaign economics without inventing per-zone attribution.
    spend, orders, drr = row["spend"], row["orders"], row["drr"]
    verdict = "no_data"
    if spend is not None and orders is not None and (spend > 0 or orders > 0):
        verdict = "keep" if row["revenue"] is not None else "no_data"
        if (orders == 0 and spend >= 3000) or (
            drr is not None and drr > 25 and spend >= 5000
        ):
            verdict = "pause"
    pairs = [
        {"campaign_id": payload.campaign_id, "nm_id": n["nm_id"]}
        for advert in adverts
        if advert.get("id") == payload.campaign_id
        for n in advert.get("nm_settings", [])
        if isinstance(n.get("nm_id"), int)
    ]
    clusters, missing_pairs = [], []
    for start in range(0, len(pairs), 60):
        chunk = pairs[start : start + 60]
        response = read(
            "search_cluster_stats",
            {
                "date_from": end - timedelta(days=payload.days - 1),
                "date_to": end,
                "items": chunk,
            },
        )
        seen = set()
        for item in response.get("items", response.get("stats", [])):
            campaign_id = item.get("advertId", item.get("advert_id"))
            nm_id = item.get("nmId", item.get("nm_id"))
            if {"campaign_id": campaign_id, "nm_id": nm_id} not in chunk:
                continue
            seen.add(nm_id)
            clusters.extend({"nm_id": nm_id, **c} for c in aggregate_clusters(item))
        missing_pairs.extend(p for p in chunk if p["nm_id"] not in seen)
    clusters.sort(key=lambda c: -(c.get("spend") or 0))
    candidates = [
        c
        for c in clusters
        if c.get("orders") == 0
        and c.get("baskets") == 0
        and c.get("avg_pos") is not None
        and c["avg_pos"] > 50
        and c.get("views") is not None
        and c["views"] >= 30
    ]
    search_spend, search_orders = total(clusters, "spend"), total(clusters, "orders")
    placements = row.get("placements") or {}
    if verdict == "keep":
        if (
            clusters
            and not missing_pairs
            and search_spend is not None
            and search_spend >= 500
            and search_orders == 0
            and orders
            and orders > 0
            and placements.get("search")
            and placements.get("recommendations")
        ):
            verdict = "cut_search"
        elif candidates:
            verdict = "minus_clusters"
        elif (
            row["multiplier"] is not None
            and row["multiplier"] < 1
            and row["ctr"] is not None
            and row["ctr"] >= 1
        ):
            verdict = "raise_bid"
    avg_check = ratio(row["revenue"], orders)
    reasons = [
        {"metric": k, "value": row[k]}
        for k in (
            "spend",
            "orders",
            "drr",
            "cpo",
            "ctr",
            "placements",
            "multiplier",
            "budget_left",
            "days_left",
        )
    ]
    reasons.extend(
        [
            {"metric": "average_check", "value": avg_check},
            {
                "metric": "search_spend",
                "value": search_spend if clusters and not missing_pairs else None,
            },
            {
                "metric": "search_orders",
                "value": search_orders if clusters and not missing_pairs else None,
            },
        ]
    )
    return {
        **stamp(),
        "campaign_id": payload.campaign_id,
        "period": overview["period"],
        "verdict": verdict,
        "reasons": reasons,
        "top_clusters": clusters[:3],
        "minus_candidates": candidates,
        "missing_pairs": missing_pairs,
        "missing": overview.get("missing", []),
        "cluster_reason": "No cluster data returned" if not clusters else None,
        "rules": "pause: 0 orders with spend >=3000 RUB, or DRR >25% with spend >=5000 RUB; cut_search: search spend >=500 with 0 search orders and positive campaign orders, both zones on; minus: 0 orders/baskets, avg_pos >50, views >=30; raise_bid: multiplier <1 and CTR >=1%; missing economics -> no_data",
        "null_reason": overview["null_reason"],
        "source": overview["source"],
    }


def bounded_reader(
    read: Reader,
    read_once: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
) -> Reader:
    """Share one 50-second observation budget across a composite's SDK calls."""
    deadline = monotonic() + 50

    def observe(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return {
                "ok": False,
                "error": {
                    "kind": "observation_deadline",
                    "operation": operation,
                    "message": "Composite observation budget exhausted; narrow campaign_ids and retry",
                    "retryable": False,
                },
            }
        return (
            read_once(operation, payload, remaining)
            if read_once is not None
            else read(operation, payload)
        )

    return observe


def register_analytics(
    mcp: Any,
    read: Reader,
    read_once: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
) -> None:
    definitions = [
        (
            "wb_portfolio_overview",
            PortfolioPayload,
            portfolio,
            False,
            "Campaign portfolio: spend, revenue, DRR, bids, budgets and depletion; closed dates only.",
        ),
        (
            "wb_campaign_diagnose",
            DiagnosePayload,
            diagnose,
            True,
            "Read-only campaign diagnosis with numeric evidence and explicit heuristic thresholds.",
        ),
        (
            "wb_get_campaigns_budgets",
            IDsPayload,
            lambda r, p: budgets(r, p.ids),
            True,
            "Fresh scoped budgets for up to 50 campaign ids; no cache.",
        ),
        (
            "wb_spend_forecast",
            ForecastPayload,
            forecast,
            False,
            "Depletion forecast: default active_with_budget ranks all eligible and returns the lowest 9; totals cover all eligible, scope=all capped at9, explicit IDs override.",
        ),
        (
            "wb_get_card",
            CardPayload,
            lambda r, p: card(r, p.nm_id),
            True,
            "Exact seller card by nm_id, sizes, chrtID and prices; unavailable fields null.",
        ),
        (
            "wb_get_stocks_by_nm",
            StockPayload,
            lambda r, p: stocks_by_nm(r, p.nm_ids, p.warehouse),
            True,
            "FBS stocks resolved by nm_ids; choose explicit warehouse or first confirmed FBS warehouse.",
        ),
        (
            "wb_get_warehouses",
            Input,
            lambda r, p: warehouses(r),
            False,
            "Seller warehouses with id, name, office and delivery type.",
        ),
    ]
    from .server import READ_ANNOTATIONS

    for name, model, handler, required, description in definitions:
        # Keep closure bindings out of the MCP function schema.
        def bind(model, handler, name):
            def tool(payload: object = None) -> dict[str, Any]:
                reader = (
                    bounded_reader(read, read_once)
                    if name in {"wb_spend_forecast", "wb_campaign_diagnose"}
                    else read
                )
                return handler(reader, model.model_validate(payload or {}))

            return tool

        mcp.tool(
            name=name,
            description=description,
            annotations=READ_ANNOTATIONS,
            structured_output=True,
        )(bind(model, handler, name))
        mcp.register_payload_input(name, model, required=required)
