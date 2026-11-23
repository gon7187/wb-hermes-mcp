"""Forecast cash depletion without per-campaign minimum-bid lookups."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from .analytics import ForecastPayload, Reader, budgets, number, ratio, stamp, total
from .shaping import closed_date


def forecast(read: Reader, payload: ForecastPayload) -> dict[str, Any]:
    end = closed_date()
    scope = "campaign_ids" if payload.campaign_ids else payload.scope
    requested = list(dict.fromkeys(payload.campaign_ids or []))
    response = read("list_campaigns", {"campaign_ids": requested} if requested else {})
    empty_totals = dict.fromkeys(
        (
            "daily_spend",
            "forecast_spend",
            "budget_left",
            "days_to_zero_min",
            "campaigns_below_2_days",
            "campaigns_below_7_days",
        )
    )
    base: dict[str, Any] = {
        **stamp(),
        "scope_requested": payload.scope,
        "scope_applied": scope,
        "days": payload.days,
        "totals_scope": "all_eligible_campaigns",
        "threshold_basis": "Unrounded budget / (fullstats spend over 7 closed days / 7); running campaigns only",
        "closed_through": str(end),
        "basis": [str(end - timedelta(days=6)), str(end)],
    }
    if response.get("ok") is False or not isinstance(response.get("adverts"), list):
        return {
            **base,
            "ok": False,
            "error": response.get("error")
            or {
                "kind": "campaign_listing_unconfirmed",
                "message": "WB omitted adverts; portfolio scope is unknown",
            },
            "campaigns": [],
            "totals": empty_totals,
            "ranking_complete": False,
            "eligible_count": None,
            "skipped_count": None,
            "skipped_reason": "campaign_listing_unconfirmed",
        }
    adverts = {
        row["id"]: row
        for row in response["adverts"]
        if isinstance(row, dict)
        and type(row.get("id")) is int
        and (not requested or row["id"] in requested)
    }
    if scope == "all" and len(adverts) > 9:
        return {
            **base,
            "ok": False,
            "error": {
                "kind": "forecast_scope_limit",
                "requested": len(adverts),
                "limit": 9,
                "message": "Scope all exceeds 9 campaigns; narrow campaign_ids to 9 or use scope=active_with_budget.",
            },
            "campaigns": [],
            "totals": empty_totals,
            "ranking_complete": False,
            "eligible_count": None,
            "skipped_count": len(adverts),
            "skipped_reason": "scope_all_exceeds_9",
        }
    skipped: Counter[str] = Counter()
    missing: list[dict[str, Any]] = []
    uncertain = 0
    ids = list(adverts)
    if scope == "active_with_budget":
        ids = []
        for campaign_id, advert in adverts.items():
            if advert.get("status") == 9:
                ids.append(campaign_id)
            elif type(advert.get("status")) is int:
                skipped["status_not_active"] += 1
            else:
                uncertain += 1
                skipped["status_unavailable"] += 1
                missing.append(
                    {"campaign_id": campaign_id, "reason": "WB omitted campaign status"}
                )
    absent_ids = [
        campaign_id for campaign_id in requested if campaign_id not in adverts
    ]
    uncertain += len(absent_ids)
    missing.extend(
        {"campaign_id": campaign_id, "reason": "WB omitted requested campaign"}
        for campaign_id in absent_ids
    )
    budget_map: dict[int, dict[str, Any]] = {}
    for start in range(0, len(ids), 50):
        budget_map.update(
            {
                row["campaign_id"]: row
                for row in budgets(read, ids[start : start + 50])["budgets"]
            }
        )
    eligible: list[int] = []
    for campaign_id in ids:
        budget = budget_map[campaign_id]["budget_left"]
        if scope == "active_with_budget" and budget is None:
            uncertain += 1
            skipped["budget_unavailable"] += 1
            missing.append(
                {
                    "campaign_id": campaign_id,
                    "reason": budget_map[campaign_id]["reason"],
                }
            )
        elif scope == "active_with_budget" and budget <= 0:
            skipped["budget_not_positive"] += 1
        else:
            eligible.append(campaign_id)
    stats: dict[int, dict[str, Any]] = {}
    stats_errors: dict[int, Any] = {}
    for start in range(0, len(eligible), 50):
        chunk = eligible[start : start + 50]
        response = read(
            "campaign_stats",
            {
                "campaign_ids": chunk,
                "date_from": end - timedelta(days=6),
                "date_to": end,
            },
        )
        stats.update(
            {
                row["advertId"]: row
                for row in response.get("data") or []
                if isinstance(row, dict) and row.get("advertId") in chunk
            }
        )
        for campaign_id in chunk:
            if (
                campaign_id not in stats
                or number(stats[campaign_id].get("sum")) is None
            ):
                stats_errors[campaign_id] = (
                    response.get("error")
                    or "WB omitted campaign spend for the closed window"
                )
    rows = []
    exact_depletion: dict[int, float | None] = {}
    exact_spend: dict[int, float | None] = {}
    unknown_depletion = 0
    for campaign_id in eligible:
        spend = number(stats.get(campaign_id, {}).get("sum"))
        daily = ratio(spend, 7)
        budget = budget_map[campaign_id]["budget_left"]
        status = adverts[campaign_id].get("status")
        exact_spend[campaign_id] = spend
        exact = (
            budget / (spend / 7)
            if status == 9 and budget is not None and spend is not None and spend > 0
            else None
        )
        exact_depletion[campaign_id] = exact
        depletion = round(exact, 2) if exact is not None else None
        projection = (
            round(spend / 7 * payload.days, 2)
            if spend is not None and status == 9
            else 0.0
            if status == 11
            else None
        )
        row = {
            "campaign_id": campaign_id,
            "daily_spend": daily,
            "forecast_spend": projection,
            "budget_left": budget,
            "days_to_zero": depletion,
            "days_left": depletion,
            "status": status,
        }
        reason: dict[str, Any] = {}
        if campaign_id in stats_errors:
            reason["statistics"] = stats_errors[campaign_id]
        if budget is None:
            reason["budget_left"] = budget_map[campaign_id]["reason"]
        if status not in {9, 11}:
            reason["forecast_spend"] = (
                "Only confirmed running/paused status has a forecast"
            )
        if reason:
            missing.append({"campaign_id": campaign_id, "reasons": reason})
        if status not in {9, 11} or (status == 9 and (spend is None or budget is None)):
            unknown_depletion += 1
        rows.append(row)
    complete = uncertain == 0 and unknown_depletion == 0
    ranked = (
        [row for row in rows if row["daily_spend"] is not None]
        if scope == "active_with_budget"
        else rows
    )
    ranked.sort(
        key=lambda row: (
            exact_depletion[row["campaign_id"]] is None,
            exact_depletion[row["campaign_id"]] or 0,
            row["campaign_id"],
        )
    )
    selected = ranked[:9] if scope == "active_with_budget" else ranked
    if scope == "active_with_budget":
        if len(ranked) > 9:
            skipped["outside_top_9"] = len(ranked) - 9
        if len(ranked) < len(rows):
            skipped["not_ranked_missing_statistics"] = len(rows) - len(ranked)
    totals = {
        key: total(rows, key)
        for key in ("daily_spend", "forecast_spend", "budget_left")
    }
    spend_values = [value for value in exact_spend.values() if value is not None]
    totals["daily_spend"] = (
        round(sum(spend_values) / 7, 2) if len(spend_values) == len(rows) else None
    )
    projections = []
    for row in rows:
        spend = exact_spend[row["campaign_id"]]
        projections.append(
            spend / 7 * payload.days
            if row["status"] == 9 and spend is not None
            else 0
            if row["status"] == 11
            else None
        )
    known_projections = [value for value in projections if value is not None]
    totals["forecast_spend"] = (
        round(sum(known_projections), 2)
        if len(known_projections) == len(rows)
        else None
    )
    depletions = [value for value in exact_depletion.values() if value is not None]
    totals.update(
        days_to_zero_min=round(min(depletions), 2) if complete and depletions else None,
        campaigns_below_2_days=sum(value < 2 for value in depletions)
        if complete
        else None,
        campaigns_below_7_days=sum(value < 7 for value in depletions)
        if complete
        else None,
    )
    if uncertain:
        totals = empty_totals
    return {
        **base,
        "ok": complete,
        "campaigns": selected,
        "totals": totals,
        "listed_count": len(adverts),
        "requested_count": len(requested) if requested else None,
        "eligible_count": len(eligible),
        "eligible_count_exact": uncertain == 0,
        "returned_count": len(selected),
        "skipped_count": (len(requested) if requested else len(adverts))
        - len(selected),
        "skipped_reason": dict(skipped),
        "ranking_complete": complete,
        "selection_scope": "all_eligible_campaigns"
        if complete
        else "evaluated_campaigns_only",
        "coverage": {
            "budget_checked": len(ids),
            "statistics_requested": len(eligible),
            "statistics_confirmed": len(eligible) - len(stats_errors),
            "eligibility_unknown": uncertain,
            "depletion_unknown": unknown_depletion,
        },
        "missing": missing,
        "missing_campaign_ids": absent_ids,
        "error": None
        if complete
        else {
            "kind": "forecast_incomplete",
            "message": "WB evidence is incomplete; rows are evaluated candidates only, not a global depletion ranking. Narrow campaign_ids and retry.",
        },
        "assumption": "Daily spend = last 7 closed calendar days / 7; running campaigns continue at that rate, paused spend 0; no deposits/status changes; not a guarantee",
        "null_reason": "Missing WB evidence is unknown; zero historical spend has no finite depletion date",
        "source": "adverts status; fullstats sum; POST /api/advert/v2/budget RUB total; no minimum-bid lookups",
    }
