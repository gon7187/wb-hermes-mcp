"""Shared read-result shaping and bounded, recoverable MCP responses."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


def closed_through() -> str:
    return (
        datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
    ).isoformat()


def closed_date() -> date:
    return date.fromisoformat(closed_through())


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: redact(item)
            for key, item in value.items()
            if key.lower() not in {"authorization", "token", "wb_api_token", "api_key"}
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    token = os.getenv("WB_API_TOKEN")
    if isinstance(value, str) and token:
        return value.replace(token, "[REDACTED]")
    return value


def compact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: compact(item)
            for key, item in value.items()
            if key not in {"apps", "days", "stat", "dailyStats", "appType", "app_type"}
        }
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value


def _lists(value: Any) -> list[list[Any]]:
    if isinstance(value, list):
        return [value] + [rows for item in value for rows in _lists(item)]
    if isinstance(value, dict):
        return [rows for item in value.values() for rows in _lists(item)]
    return []


def _aggregate_rows(rows: list[Any]) -> dict[str, Any]:
    metrics = {
        "spend",
        "sum",
        "orders",
        "clicks",
        "views",
        "baskets",
        "atbs",
        "revenue",
        "sum_price",
    }
    objects = [row for row in rows if isinstance(row, dict)]
    fields = {key for row in objects for key in row if key in metrics}
    totals: dict[str, Any] = {}
    for field in fields:
        values = [row.get(field) for row in objects]
        numbers = [
            value
            for value in values
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        ]
        totals[field] = round(sum(numbers), 2) if len(numbers) == len(rows) else None
    return {"rows": len(rows), "totals": totals}


def shape_result(
    tool: str, raw: dict[str, Any], detail: str, max_bytes: int
) -> dict[str, Any]:
    original = redact(raw)
    original.setdefault("closed_through", closed_through())
    result = original if detail == "full" else compact(original)
    result.setdefault("truncated", False)
    if len(_json(result)) <= max_bytes:
        return result

    encoded = _json(original)
    dump_dir = Path(
        os.getenv("WB_MCP_DUMP_DIR", "~/.local/state/wb-mcp/dumps")
    ).expanduser()
    dump_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    dump_path = (
        dump_dir / f"{stamp}-{tool}-{hashlib.sha256(encoded).hexdigest()[:12]}.json"
    )
    with dump_path.open("xb") as output:
        os.chmod(dump_path, 0o600)
        output.write(encoded)
    # Count the records in the widest collection, not scalar leaves or nested metrics.
    rows = max(_lists(result), key=len, default=[])
    total_rows = len(rows)
    aggregation = _aggregate_rows(rows)
    result["aggregation"] = aggregation
    result.update(
        truncated=True,
        dump_path=str(dump_path),
        total_rows=total_rows,
        returned_rows=total_rows,
    )
    while len(_json(result)) > max_bytes:
        candidates = [items for items in _lists(result) if items]
        if not candidates:
            return {
                **(
                    {"server_version": original["server_version"]}
                    if "server_version" in original
                    else {}
                ),
                "closed_through": original["closed_through"],
                "truncated": True,
                "dump_path": str(dump_path),
                "total_rows": total_rows,
                "returned_rows": 0,
                "aggregation": aggregation,
                "reason": "Response exceeds max_bytes; complete result saved in dump_path.",
            }
        largest = max(candidates, key=lambda items: len(_json(items)))
        del largest[max(0, len(largest) // 2) :]
        result["returned_rows"] = len(rows)
    return result


def aggregate_clusters(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Combine daily query metrics; missing source values stay unknown."""
    groups: dict[str, list[dict[str, Any]]] = {}
    daily = raw.get("dailyStats", raw.get("daily_stats", []))
    for day in daily if isinstance(daily, list) else []:
        stat = day.get("stat", {}) if isinstance(day, dict) else {}
        if not isinstance(stat, dict):
            continue
        query = stat.get("normQuery", stat.get("norm_query"))
        if query is not None:
            groups.setdefault(str(query), []).append(stat)
    result: list[dict[str, Any]] = []
    aliases = {
        "views": ("views",),
        "clicks": ("clicks",),
        "spend": ("spend",),
        "orders": ("orders",),
        "baskets": ("atbs", "baskets"),
    }
    for query, stats in groups.items():
        row: dict[str, Any] = {"norm_query": query}
        missing = []
        for field, names in aliases.items():
            values = [
                next((stat[key] for key in names if key in stat), None)
                for stat in stats
            ]
            if all(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                for value in values
            ):
                row[field] = round(
                    sum(value for value in values if isinstance(value, (int, float))), 2
                )
            else:
                row[field] = None
                missing.append(field)
        row["ctr"] = (
            round(row["clicks"] / row["views"] * 100, 2)
            if row["views"] and row["clicks"] is not None
            else None
        )
        positions = [
            (
                stat.get("avgPosition", stat.get("avgPos", stat.get("avg_pos"))),
                stat.get("views"),
            )
            for stat in stats
        ]
        numeric_positions = [
            (pos, views)
            for pos, views in positions
            if isinstance(pos, (int, float)) and isinstance(views, (int, float))
        ]
        position_views = sum(views for _, views in numeric_positions)
        if len(numeric_positions) == len(positions) and position_views:
            row["avg_pos"] = round(
                sum(pos * views for pos, views in numeric_positions) / position_views, 2
            )
        else:
            row["avg_pos"] = None
            missing.append("avg_pos")
        orders, baskets, avg_pos, views = (
            row[key] for key in ("orders", "baskets", "avg_pos", "views")
        )
        row["junk"] = (
            (orders == 0 and baskets == 0 and avg_pos > 50 and views >= 30)
            if all(
                isinstance(value, (int, float))
                for value in (orders, baskets, avg_pos, views)
            )
            else None
        )
        if missing:
            row["missing_reason"] = {key: "not_returned_by_wb" for key in missing}
        result.append(row)
    return result
