"""Bounded views over daily, credential-free request evidence."""

from __future__ import annotations

import json
import math
import re
from collections import Counter, deque
from datetime import date
from typing import Any, Literal

from pydantic import ConfigDict, Field, StrictInt, field_validator
from pydantic_core import SchemaError, SchemaValidator, core_schema

from .server import PayloadModel
from .transport import _log_directory, _rate_headers

ERROR_KINDS = frozenset(
    {
        "rate_limited",
        "service_unavailable",
        "deprecated_on_wb",
        "token_scope",
        "wb_rejected",
        "transport_error",
        "response_unverified",
        "serialization_error",
    }
)


class RequestLogInput(PayloadModel):
    model_config = ConfigDict(extra="forbid")
    date: date
    format: Literal["summary", "jsonl", "table"] = "summary"
    limit: StrictInt = Field(default=200, ge=1, le=10_000)
    offset: StrictInt = Field(default=0, ge=0, le=1_000_000)
    tail: bool = False
    tool: str | None = Field(
        default=None, max_length=100, pattern=r"^wb_[a-zA-Z0-9_]+$"
    )
    path_regex: str | None = Field(default=None, max_length=128)
    status: StrictInt | None = Field(default=None, ge=100, le=599)
    min_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @field_validator("path_regex")
    @classmethod
    def safe_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            _path_validator(value)
        return value


def _path_validator(pattern: str) -> SchemaValidator:
    try:
        return SchemaValidator(
            core_schema.str_schema(pattern=pattern, regex_engine="rust-regex")
        )
    except SchemaError as error:
        raise ValueError(
            "Invalid path_regex; Rust regex supports groups and alternation, but not lookarounds or backreferences"
        ) from error


def _row(value: Any, detail: str) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    path, ms = value.get("path"), value.get("ms")
    if (
        not isinstance(path, str)
        or len(path) > 512
        or not isinstance(ms, (int, float))
        or isinstance(ms, bool)
        or not math.isfinite(ms)
        or ms < 0
    ):
        return None
    result = {
        key: value[key]
        for key in ("ts", "host", "method", "path", "status", "ms")
        if key in value
    }
    status = result.get("status")
    result["status"] = status if type(status) is int and 100 <= status <= 599 else None
    tool = value.get("tool")
    result["tool"] = (
        tool
        if isinstance(tool, str) and re.fullmatch(r"wb_[a-zA-Z0-9_]{1,96}", tool)
        else None
    )
    kind = value.get("error_kind")
    result["error_kind"] = (
        kind if isinstance(kind, str) and kind in ERROR_KINDS else None
    )
    if detail == "full":
        result["rate_headers"] = _rate_headers(value.get("rate_headers"))
    return result


def request_log(
    day: date,
    *,
    format: str = "summary",
    limit: int = 200,
    offset: int = 0,
    tail: bool = False,
    tool: str | None = None,
    path_regex: str | None = None,
    status: int | None = None,
    min_ms: float | None = None,
    detail: str = "compact",
) -> dict[str, Any]:
    options = RequestLogInput.model_validate(
        {
            "date": day,
            "format": format,
            "limit": limit,
            "offset": offset,
            "tail": tail,
            "tool": tool,
            "path_regex": path_regex,
            "status": status,
            "min_ms": min_ms,
        }
    )
    pattern = _path_validator(path_regex) if path_regex is not None else None
    path = _log_directory() / f"{day.isoformat()}.jsonl"
    result: dict[str, Any] = {
        "date": day.isoformat(),
        "file": str(path),
        "format": options.format,
    }
    count = invalid = unknown_tool = unknown_kind = rate_hits = 0
    durations: list[float] = []
    statuses: Counter[str] = Counter()
    kinds: Counter[str] = Counter()
    slowest: dict[str, float] = {}
    selected: deque[dict[str, Any]] = deque(maxlen=limit + offset if tail else limit)
    if path.exists():
        with path.open(encoding="utf-8", errors="replace") as source:
            while line := source.readline(65_537):
                if len(line) > 65_536:
                    while line and not line.endswith("\n"):
                        line = source.readline(65_537)
                    invalid += 1
                    continue
                try:
                    row = _row(json.loads(line), detail)
                except (ValueError, TypeError, OverflowError):
                    row = None
                if row is None:
                    invalid += 1
                    continue
                if (
                    (tool is not None and row["tool"] != tool)
                    or (status is not None and row["status"] != status)
                    or (min_ms is not None and row["ms"] < min_ms)
                    or (
                        pattern is not None
                        and not pattern.isinstance_python(row["path"])
                    )
                ):
                    continue
                count += 1
                unknown_tool += row["tool"] is None
                rate_hits += row["status"] == 429 or row["error_kind"] == "rate_limited"
                failed = (
                    row["status"] is None
                    or row["status"] >= 400
                    or row["error_kind"] is not None
                )
                unknown_kind += failed and row["error_kind"] is None
                if failed:
                    statuses[
                        str(row["status"]) if row["status"] is not None else "unknown"
                    ] += 1
                    if row["error_kind"] is not None:
                        kinds[row["error_kind"]] += 1
                if format == "summary":
                    durations.append(row["ms"])
                    slowest[row["path"]] = max(row["ms"], slowest.get(row["path"], 0))
                elif tail or count > offset and len(selected) < limit:
                    selected.append(row)
    if format != "summary":
        rows = list(selected)
        if tail:
            rows = rows[: max(0, len(rows) - offset)] if offset else rows
        result.update(
            matched_rows=count,
            returned_rows=len(rows),
            offset=offset,
            tail=tail,
            invalid_lines=invalid,
            has_more=count > len(rows) + offset,
        )
        if format == "jsonl":
            result["jsonl"] = "".join(
                json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                for row in rows
            )
        else:
            result["rows"] = rows
        return result
    durations.sort()
    top = sorted(slowest.items(), key=lambda item: (-item[1], item[0]))[:5]
    result.update(
        calls=count,
        errors_by_status=dict(sorted(statuses.items())),
        errors_by_kind=dict(sorted(kinds.items())),
        p50_ms=durations[math.ceil(len(durations) * 0.5) - 1] if durations else None,
        p95_ms=durations[math.ceil(len(durations) * 0.95) - 1] if durations else None,
        percentile_method="nearest_rank",
        slowest_paths=[{"path": name, "ms": ms} for name, ms in top],
        rate_limit_hits=rate_hits,
        http_429=statuses["429"],
        unknown_tool=unknown_tool,
        unknown_error_kind=unknown_kind,
        invalid_lines=invalid,
    )
    if unknown_tool or unknown_kind:
        result["note"] = (
            "Legacy/missing tool or error_kind remains unknown; filters and counters use recorded facts."
        )
    # Leave room for the shared server_version/closed_through response metadata.
    for width in (96, 64, 32, 16):
        if (
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
            <= 880
        ):
            break
        result["slowest_paths"] = [
            {("path" if len(name) <= width else "path_prefix"): name[:width], "ms": ms}
            for name, ms in top
        ]
    if (
        len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        > 880
    ):
        for field in ("errors_by_status", "errors_by_kind"):
            values = result[field]
            ranked = sorted(values.items(), key=lambda pair: (-pair[1], pair[0]))
            result[field] = dict(ranked[:3])
            if len(ranked) > 3:
                result[field + "_other"] = sum(value for _, value in ranked[3:])
        result["note"] = (
            "Bounded summary; path_prefix and *_other mark condensed details. Full evidence is in file."
        )
    return result
