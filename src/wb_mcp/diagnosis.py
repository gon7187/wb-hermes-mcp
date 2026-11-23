"""Ordered advertising decisions with observed evidence and conservative actions."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .analytics import (
    Reader,
    _card_content,
    _uniform,
    budgets,
    card,
    number,
    ratio,
    stamp,
    total,
)
from .shaping import aggregate_clusters, closed_date


def reason(code: str, **evidence: Any) -> dict[str, Any]:
    return {"code": code, "evidence": evidence}


def choose_verdict(f: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """First matching published rule wins; unknown earlier gates stop inference."""

    def unknown(*fields: str):
        return "no_data", reason("missing_decision_evidence", fields=list(fields))

    spend, orders, drr = f.get("spend"), f.get("orders"), f.get("drr")
    if not f.get("has_stats") or spend is None or orders is None:
        return unknown("statistics", "spend", "orders")
    if orders == 0 and spend < 1000:
        return "no_data", reason(
            "insufficient_spend", orders=orders, spend=spend, threshold=1000
        )
    age = f.get("age_days")
    if age is None:
        return unknown("age_days", "created")
    if age < 7:
        return "too_young", reason(
            "campaign_too_young",
            age_days=age,
            minimum_age_days=7,
            created=f.get("created"),
            decide_from=f.get("decide_from"),
        )
    if f.get("status") is None:
        return unknown("status")
    if f["status"] != 9:
        return "not_running", reason(
            "campaign_not_running", observed_status=f["status"], expected_status=9
        )
    if f.get("days_left") is None:
        return unknown("days_left", "budget_left", "daily_spend")
    if f["days_left"] < 1.5:
        return "budget_low", reason(
            "budget_below_threshold", days_left=f["days_left"], threshold=1.5
        )
    search, rec = f.get("search"), f.get("recommendations")
    if search is False and rec is False:
        return "dead", reason(
            "both_placements_disabled", search=False, recommendations=False
        )
    if search is not True and rec is not True:
        return unknown("placements")
    if drr is None:
        return unknown("drr", "revenue")
    if drr <= 15 and orders > 0:
        return "keep", reason("drr_within_target", drr=drr, target=15, orders=orders)
    multiplier = f.get("multiplier_search")
    if 15 < drr <= 25:
        previous = f.get("previous_orders")
        if previous is None:
            return unknown("previous_orders")
        if orders > previous:
            return "keep", reason(
                "orders_growing", drr=drr, orders=orders, previous_orders=previous
            )
        if orders < previous:
            if multiplier is None:
                return unknown("multiplier_search")
            verdict = "cut_bid" if multiplier > 1.15 else "minus_clusters"
            return verdict, reason(
                "orders_falling",
                drr=drr,
                orders=orders,
                previous_orders=previous,
                multiplier_search=multiplier,
                threshold=1.15,
            )
    cpc = f.get("payment_type") == "cpc"
    if 25 < drr <= 50:
        if search is None:
            return unknown("placements.search")
        if search and not cpc:
            if f.get("junk_share") is None:
                return unknown("junk_share")
            if f["junk_share"] >= 0.15:
                return "minus_clusters", reason(
                    "junk_spend_above_threshold",
                    drr=drr,
                    junk_share=f["junk_share"],
                    threshold=0.15,
                )
        if multiplier is None:
            return unknown("multiplier_search")
        if multiplier > 1.15:
            return "cut_bid", reason(
                "bid_above_floor", drr=drr, multiplier_search=multiplier, threshold=1.15
            )
        if search and not cpc:
            if f.get("at_floor") is None:
                return unknown("at_floor")
            if f["at_floor"]:
                return "review_clusters", reason(
                    "review_clusters_at_floor",
                    drr=drr,
                    multiplier_search=multiplier,
                    at_floor=True,
                )
    if drr > 50:
        if search is None:
            return unknown("placements.search")
        if search and not cpc:
            if f.get("junk_count") is None:
                return unknown("junk_count")
            if f["junk_count"] > 0:
                return "cut_search", reason(
                    "high_drr_search_junk",
                    drr=drr,
                    junk_clusters=f["junk_count"],
                    threshold=50,
                )
        if search is False:
            return "pause", reason(
                "high_drr_without_search", drr=drr, threshold=50, search=False
            )
    if drr > 40 and orders <= 2:
        if f.get("baskets") is None:
            return unknown("baskets")
        if f["baskets"] >= 20:
            return "card_problem", reason(
                "card_funnel_problem",
                baskets=f["baskets"],
                orders=orders,
                drr=drr,
                min_baskets=20,
                max_orders=2,
                drr_threshold=40,
            )
    if cpc:
        return "bid_only", reason(
            "cpc_cluster_not_applicable",
            payment_type="cpc",
            drr=drr,
            multiplier_search=multiplier,
        )
    return "no_data", reason(
        "no_matching_rule",
        drr=drr,
        orders=orders,
        previous_orders=f.get("previous_orders"),
        multiplier_search=multiplier,
        search=search,
    )


# Protective equivalence only: this vocabulary never proves a query irrelevant.
_CORE_SYNONYMS = (
    ("стеллаж", "этажерк", "полк", "полоч", "bookshelf", "bookcase", "shelving"),
    ("стол", "table", "desk"),
    ("шкаф", "гардероб", "wardrobe", "closet", "cupboard"),
    ("стул", "стуль", "chair"),
    ("кресл", "armchair"),
    ("комод", "dresser"),
    ("кроват", "bed"),
)

_STOP_WORDS = {"для", "with", "товар", "the", "and"}


def _tokens(text: str) -> set[str]:
    return {
        t
        for t in re.findall(r"[^\W\d_]+", text.casefold().replace("ё", "е"))
        if len(t) >= 4 and t not in _STOP_WORDS
    }


def protect_core(
    rows: list[dict[str, Any]], cards: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        product = cards.get(row["nm_id"], {})
        title, subject = product.get("title"), product.get("subjectName")
        terms = _tokens(f"{title or ''} {subject or ''}")
        query_terms = _tokens(row["norm_query"])
        core = any(
            a.startswith(b) or b.startswith(a) for a in terms for b in query_terms
        )
        core |= any(
            any(t.startswith(s) for t in terms for s in family)
            and any(q.startswith(s) for q in query_terms for s in family)
            for family in _CORE_SYNONYMS
        )
        protected = {
            **row,
            "core": True if core else None,
            "relevance": "protected_product_core" if core else "unconfirmed",
        }
        if core:
            protected["junk"] = False
        elif row.get("junk") is True and (not title or not subject):
            protected["junk"] = None
            protected["relevance_reason"] = (
                "WB product title/subject missing; core relevance unknown"
            )
        result.append(protected)
    return result


def _created(advert: dict[str, Any], end) -> tuple[int | None, str | None, str | None]:
    value = (advert.get("timestamps") or {}).get("created")
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            return None, value, None
        created = parsed.astimezone(ZoneInfo("Europe/Moscow")).date()
        if created > end:
            return None, value, str(created + timedelta(days=7))
        return (end - created).days, value, str(created + timedelta(days=7))
    except (ValueError, TypeError):
        return None, value, None


def _minimum_bids(
    read: Reader, advert: dict[str, Any], missing: list
) -> tuple[dict[int, dict[str, float]], dict[str, Any]]:
    nms = advert.get("nm_settings") or []
    ids = list(
        dict.fromkeys(n.get("nm_id") for n in nms if type(n.get("nm_id")) is int)
    )
    payment = (advert.get("settings") or {}).get("payment_type")
    search = _uniform(
        [ratio((n.get("bids_kopecks") or {}).get("search"), 100) for n in nms]
    )
    rec = _uniform(
        [ratio((n.get("bids_kopecks") or {}).get("recommendations"), 100) for n in nms]
    )
    if not 1 <= len(ids) <= 50 or payment not in {"cpm", "cpc"}:
        missing.append(
            reason(
                "minimum_scope_unavailable",
                product_count=len(ids),
                payment_type=payment,
            )
        )
        return {}, {
            "search": search,
            "recommendations": rec,
            "min_search": None,
            "min_recommendations": None,
            "multiplier_search": None,
            "at_floor": None,
        }
    response = read(
        "minimum_campaign_bids",
        {
            "campaign_id": advert["id"],
            "nm_ids": ids,
            "payment_type": payment,
            "placement_types": ["search", "recommendation"],
        },
    )
    minima = {}
    for row in response.get("bids") or []:
        if row.get("nm_id") not in ids:
            continue
        minima[row["nm_id"]] = {
            b["type"]: b["value"] / 100
            for b in row.get("bids") or []
            if b.get("type") in {"search", "recommendation"}
            and number(b.get("value")) is not None
        }
    if response.get("error"):
        missing.append(
            reason(
                "minimum_read_failed",
                source="minimum_campaign_bids",
                error=response["error"],
            )
        )
    search = _uniform(
        [ratio((n.get("bids_kopecks") or {}).get("search"), 100) for n in nms]
    )
    rec = _uniform(
        [ratio((n.get("bids_kopecks") or {}).get("recommendations"), 100) for n in nms]
    )
    min_search = _uniform([minima.get(n.get("nm_id"), {}).get("search") for n in nms])
    min_rec = _uniform(
        [minima.get(n.get("nm_id"), {}).get("recommendation") for n in nms]
    )
    multiplier = search / min_search if search is not None and min_search else None
    bid = {
        "search": search,
        "recommendations": rec,
        "min_search": min_search,
        "min_recommendations": min_rec,
        "multiplier_search": multiplier,
        "at_floor": search <= min_search if search is not None and min_search else None,
    }
    return minima, bid


def _clusters(
    read: Reader, advert: dict[str, Any], begin, end, missing: list, blockers: list
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    settings = advert.get("settings") or {}
    search = (settings.get("placements") or {}).get("search")
    if search is not True or settings.get("payment_type") == "cpc":
        blockers.append(
            "normquery только по поиску"
            if search is not True
            else "CPC: normquery и минус-фразы не применимы"
        )
        return [], [], False
    pairs = [
        {"campaign_id": advert["id"], "nm_id": n["nm_id"]}
        for n in advert.get("nm_settings") or []
        if type(n.get("nm_id")) is int
    ]
    if not pairs or len(pairs) > 50:
        missing.append(reason("cluster_scope_unavailable", pairs=len(pairs), limit=50))
        return [], pairs, False
    response = read(
        "search_cluster_stats", {"date_from": begin, "date_to": end, "items": pairs}
    )
    seen, rows = set(), []
    for item in response.get("items", response.get("stats")) or []:
        nm_id = item.get("nmId", item.get("nm_id"))
        campaign_id = item.get("advertId", item.get("advert_id"))
        if {"campaign_id": campaign_id, "nm_id": nm_id} not in pairs:
            continue
        if not isinstance(item.get("dailyStats", item.get("daily_stats")), list):
            continue
        seen.add(nm_id)
        rows.extend({"nm_id": nm_id, **c} for c in aggregate_clusters(item))
    missing_pairs = [p for p in pairs if p["nm_id"] not in seen]
    cards = {p["nm_id"]: _card_content(read, p["nm_id"]) for p in pairs}
    if missing_pairs or response.get("error"):
        missing.append(
            reason(
                "cluster_read_incomplete",
                missing_pairs=missing_pairs,
                error=response.get("error"),
            )
        )
    rows = protect_core(rows, cards)
    rows.sort(key=lambda row: -(row.get("spend") or 0))
    return rows, missing_pairs, not missing_pairs and not response.get("error")


def _actions(
    verdict: str,
    advert: dict[str, Any],
    minima: dict[int, dict[str, float]],
    blockers: list,
) -> list[dict[str, Any]]:
    campaign_id = advert["id"]
    settings = advert.get("settings") or {}
    placements = settings.get("placements") or {}
    if verdict == "cut_search":
        if (
            placements.get("recommendations") is True
            and placements.get("search") is True
        ):
            return [
                {
                    "tool": "wb_plan_update_placements",
                    "payload": {
                        "campaigns": [
                            {
                                "campaign_id": campaign_id,
                                "search": False,
                                "recommendations": True,
                            }
                        ]
                    },
                }
            ]
        blockers.append(
            "Нельзя отключить поиск: рекомендации не подтверждены включёнными, обе зоны выключать нельзя"
        )
    elif verdict == "cut_bid":
        if (
            placements.get("search") is not True
            or settings.get("payment_type") != "cpm"
        ):
            blockers.append(
                "Снижение поисковой CPM-ставки неприменимо к текущей зоне/типу оплаты"
            )
            return []
        bids = []
        for nm in advert.get("nm_settings") or []:
            floor = minima.get(nm.get("nm_id"), {}).get("search")
            current = ratio((nm.get("bids_kopecks") or {}).get("search"), 100)
            if floor is None or current is None:
                blockers.append(
                    "Живой минимум/ставка не подтверждены для всех товаров; план ставки не предложен"
                )
                return []
            if floor < current:
                bids.append(
                    {"nm_id": nm["nm_id"], "placement": "search", "bid_rub": floor}
                )
        if bids:
            return [
                {
                    "tool": "wb_plan_update_bids",
                    "payload": {"campaign_id": campaign_id, "bids": bids},
                }
            ]
        blockers.append("ставка на живом минимуме: снижать некуда")
    elif verdict == "minus_clusters":
        blockers.append(
            "Числовой junk не доказывает нерелевантность запросов; минус-фразы требуют ручной проверки ядра и смысла"
        )
    return []


def diagnose(read: Reader, payload: Any) -> dict[str, Any]:
    begin, end = payload.date_from, payload.date_to
    count_days = (end - begin).days + 1
    missing, blockers = [], []
    listing = read("list_campaigns", {"campaign_ids": [payload.campaign_id]})
    advert = next(
        (a for a in listing.get("adverts") or [] if a.get("id") == payload.campaign_id),
        None,
    )
    if advert is None:
        return {
            **stamp(),
            "campaign_id": payload.campaign_id,
            "verdict": "no_data",
            "confidence": "low",
            "reasons": [
                reason(
                    "campaign_not_returned",
                    campaign_id=payload.campaign_id,
                    error=listing.get("error"),
                )
            ],
            "suggested_actions": [],
            "blockers": ["WB не подтвердил кампанию"],
            "error": listing.get("error"),
        }
    settings = advert.get("settings") or {}
    placements = settings.get("placements") or {}
    response = read(
        "campaign_stats",
        {"campaign_ids": [payload.campaign_id], "date_from": begin, "date_to": end},
    )
    stat = next(
        (
            r
            for r in response.get("data") or []
            if r.get("advertId") == payload.campaign_id
        ),
        {},
    )
    if response.get("error") or not stat:
        missing.append(
            reason(
                "statistics_missing",
                source="campaign_stats",
                error=response.get("error"),
            )
        )
    spend, orders, revenue, clicks, views, baskets = [
        number(stat.get(k))
        for k in ("sum", "orders", "sum_price", "clicks", "views", "atbs")
    ]
    drr = (
        spend / revenue * 100
        if spend is not None and revenue is not None and revenue > 0
        else None
    )
    metrics = {
        "spend": spend,
        "orders": orders,
        "revenue": revenue,
        "drr": round(drr, 2) if drr is not None else None,
        "clicks": clicks,
        "views": views,
        "ctr": ratio(clicks, views, 100),
        "cpo": ratio(spend, orders),
        "avg_order_value": ratio(revenue, orders),
        "baskets": baskets,
    }
    budget_row = budgets(read, [payload.campaign_id])["budgets"][0]
    budget_left = budget_row["budget_left"]
    daily = spend / count_days if spend is not None else None
    days_left = (
        budget_left / daily
        if budget_left is not None and daily is not None and daily > 0
        else None
    )
    if budget_row.get("reason"):
        missing.append(
            {
                "campaign_id": payload.campaign_id,
                "reasons": {"budget_left": budget_row["reason"]},
            }
        )
    minima, bid = _minimum_bids(read, advert, missing)
    rows, missing_pairs, clusters_complete = _clusters(
        read, advert, begin, end, missing, blockers
    )
    junk_rows = [r for r in rows if r.get("junk") is True]
    classifications_known = bool(rows) and all(
        r.get("junk") is not None and number(r.get("spend")) is not None for r in rows
    )
    junk_spend = (
        total(junk_rows, "spend")
        if clusters_complete and classifications_known
        else None
    )
    cluster_spend = (
        total(rows, "spend") if clusters_complete and classifications_known else None
    )
    junk_share = (
        junk_spend / cluster_spend
        if junk_spend is not None and cluster_spend is not None and cluster_spend > 0
        else None
    )
    as_of = closed_date() + timedelta(days=1)
    age, created, decide_from = _created(advert, as_of)
    previous_orders, previous_period = None, None
    if drr is not None and 15 < drr <= 25:
        previous_end = begin - timedelta(days=1)
        previous_begin = previous_end - timedelta(days=count_days - 1)
        previous_period = {"from": str(previous_begin), "to": str(previous_end)}
        previous = read(
            "campaign_stats",
            {
                "campaign_ids": [payload.campaign_id],
                "date_from": previous_begin,
                "date_to": previous_end,
            },
        )
        previous_row = next(
            (
                r
                for r in previous.get("data") or []
                if r.get("advertId") == payload.campaign_id
            ),
            {},
        )
        previous_orders = number(previous_row.get("orders"))
        if previous_orders is None:
            missing.append(
                reason(
                    "previous_orders_missing",
                    period=previous_period,
                    error=previous.get("error"),
                )
            )
    f = {
        "has_stats": bool(stat),
        "spend": spend,
        "orders": orders,
        "age_days": age,
        "created": created,
        "decide_from": decide_from,
        "status": advert.get("status"),
        "days_left": days_left,
        "search": placements.get("search"),
        "recommendations": placements.get("recommendations"),
        "drr": drr,
        "previous_orders": previous_orders,
        "multiplier_search": bid.get("multiplier_search"),
        "at_floor": bid.get("at_floor"),
        "junk_share": junk_share,
        "junk_count": len(junk_rows)
        if clusters_complete and classifications_known
        else None,
        "baskets": baskets,
        "payment_type": settings.get("payment_type"),
    }
    verdict, matched = choose_verdict(f)
    reasons = [matched]
    if drr is not None and drr > 15:
        reasons.append(reason("drr_above_target", drr=round(drr, 2), target=15))
    if bid.get("at_floor") is True:
        reasons.append(
            reason(
                "bid_at_floor",
                multiplier_search=bid.get("multiplier_search"),
                bid=bid.get("search"),
                min=bid.get("min_search"),
            )
        )
        blockers.append("ставка на живом минимуме: снижать некуда")
    if placements.get("search") is False:
        reasons.append(
            reason(
                "search_off_recommendations_only"
                if placements.get("recommendations") is True
                else "search_disabled",
                search=False,
                recommendations=placements.get("recommendations"),
            )
        )
        reasons.append(
            reason(
                "no_data_for_clusters",
                reason="search disabled; normquery is search-only",
            )
        )
    funnel = {
        "open_rate": ratio(clicks, views, 100),
        "cart_rate": ratio(baskets, clicks, 100),
        "order_rate": ratio(orders, baskets, 100),
    }
    if (
        baskets is not None
        and baskets >= 20
        and orders is not None
        and orders / baskets <= 0.15
    ):
        reasons.append(
            reason(
                "cart_to_order_collapse",
                baskets=baskets,
                orders=orders,
                order_rate=funnel["order_rate"],
            )
        )
    if verdict == "card_problem":
        cards = [
            card(read, n["nm_id"])
            for n in advert.get("nm_settings") or []
            if type(n.get("nm_id")) is int
        ]
        reasons.append(
            reason(
                "review_price_card_feedback",
                products=[
                    {
                        "nm_id": c["nm_id"],
                        "price": c.get("price"),
                        "rating": c.get("rating"),
                        "feedbacks": c.get("feedbacks"),
                        "source": c.get("source"),
                        "rating_reason": c.get("rating_reason"),
                    }
                    for c in cards
                ],
            )
        )
    actions = _actions(verdict, advert, minima, blockers)
    confidence = (
        "high"
        if orders is not None and orders >= 10 and count_days >= 7
        else "medium"
        if orders is not None and 3 <= orders <= 9 and count_days >= 7
        else "low"
    )
    if verdict == "no_data":
        confidence = "low"
        blockers.append(
            "Недостаточно подтверждённых данных или нет совпадения со строгими правилами"
        )
    return {
        **stamp(),
        "campaign_id": payload.campaign_id,
        "name": settings.get("name"),
        "age_days": age,
        "created": created,
        "as_of": str(as_of),
        "observation_note": "Age/status/budget/placements/bids are live; financial and cluster statistics use the requested closed window",
        "status": advert.get("status"),
        "period": {"from": str(begin), "to": str(end), "closed_through": str(end)},
        "period_dates": [str(begin), str(end)],
        "metrics": metrics,
        "funnel": funnel,
        "budget": {
            "left": budget_left,
            "daily_spend": round(daily, 2) if daily is not None else None,
            "days_left": round(days_left, 2) if days_left is not None else None,
        },
        "bid": bid,
        "placements": placements,
        "clusters": {
            "total_rows": len(rows),
            "junk_spend": junk_spend,
            "junk_share": round(junk_share, 4) if junk_share is not None else None,
            "junk_share_denominator": cluster_spend,
            "junk_share_basis": "observed_search_cluster_spend",
            "top": rows[:3],
            "complete": clusters_complete,
        },
        "previous_orders": previous_orders,
        "previous_period": previous_period,
        "verdict": verdict,
        "confidence": confidence,
        "reasons": reasons,
        "suggested_actions": actions,
        "blockers": list(dict.fromkeys(blockers)),
        "top_clusters": rows[:3],
        "minus_candidates": junk_rows,
        "minus_candidates_note": "Numeric performance candidates only; semantic relevance unconfirmed, no automatic minus action",
        "missing_pairs": missing_pairs,
        "missing": missing,
        "null_reason": "WB omitted source field, divisor is zero, product bids differ, or cluster/relevance evidence is unavailable; null never means zero",
        "source": "WB adverts.created/status/placements/bids; fullstats sums; budget v2; live minimum-bids; search-only normquery; content title/subject",
    }
