"""Request evidence remains bounded, filterable and honest about legacy fields."""

import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from wb_mcp import transport
from wb_mcp.request_logs import request_log


def test_summary_uses_all_matching_rows_and_true_percentiles(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))
    rows = [
        {
            "path": "/api/analytics/v2/item-rating",
            "status": 429 if n <= 3 else 200,
            "ms": n,
            "tool": "wb_get_item_rating",
            "error_kind": "rate_limited" if n <= 3 else None,
        }
        for n in range(1, 1001)
    ]
    (tmp_path / "2026-11-23.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    result = request_log(date(2026, 11, 23))
    assert result["calls"] == 1000
    assert result["p50_ms"] == 500
    assert result["p95_ms"] == 950
    assert result["http_429"] == 3
    assert result["rate_limit_hits"] == 3
    assert result["slowest_paths"][0]["path"] == "/api/analytics/v2/item-rating"
    assert (
        len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        <= 1024
    )


def test_jsonl_filters_pagination_and_full_detail(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))
    rows = [
        {
            "path": "/slow",
            "status": 429,
            "ms": n,
            "tool": "wb_get_item_rating",
            "error_kind": "rate_limited",
            "rate_headers": {"x-ratelimit-retry": "37"},
            "token": "SECRET",
        }
        for n in range(50)
    ]
    (tmp_path / "2026-11-23.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    result = request_log(
        date(2026, 11, 23),
        format="jsonl",
        limit=20,
        offset=3,
        tool="wb_get_item_rating",
        path_regex="^/slow$",
        status=429,
        min_ms=10,
    )
    lines = [json.loads(line) for line in result["jsonl"].splitlines()]
    assert len(lines) == 20
    assert lines[0]["ms"] == 13
    assert "rate_headers" not in lines[0]
    assert "SECRET" not in json.dumps(result)
    tail = request_log(
        date(2026, 11, 23), format="table", limit=2, tail=True, detail="full"
    )
    assert [row["ms"] for row in tail["rows"]] == [48, 49]
    assert tail["rows"][0]["rate_headers"] == {"x-ratelimit-retry": "37"}


def test_legacy_unknown_fields_and_invalid_rows_are_not_invented(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))
    (tmp_path / "2026-11-23.jsonl").write_text(
        '{"path":"/legacy","status":403,"ms":5}\ninvalid\n'
    )
    result = request_log(date(2026, 11, 23))
    assert result["unknown_tool"] == 1
    assert result["unknown_error_kind"] == 1
    assert result["errors_by_status"] == {"403": 1}
    assert result["errors_by_kind"] == {}
    assert result["invalid_lines"] == 1
    assert "legacy" in result["note"].lower()


def test_safe_regex_supports_groups_and_rejects_unsupported_features(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))
    rows = [
        {"path": path, "status": 200, "ms": 1}
        for path in ("/api/fullstats", "/analytics/item-rating", "a" * 511 + "!")
    ]
    (tmp_path / "2026-11-23.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    for pattern in (
        r"^/(api|analytics)/(fullstats|item-rating)$",
        r"^/[a-z]+/[a-z-]+$",
    ):
        assert request_log(date(2026, 11, 23), path_regex=pattern)["calls"] == 2
    assert request_log(date(2026, 11, 23), path_regex=r"^(a+)+$")["calls"] == 0
    for pattern in (r"(?=x)", r"(.)\1", "("):
        with pytest.raises(ValueError, match="Invalid path_regex"):
            request_log(date(2026, 11, 23), path_regex=pattern)


def test_instrumentation_records_tool_error_and_captures_status(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))

    class Denied(Exception):
        status = 403
        body = "scope is not allowed SECRET"

    rest = SimpleNamespace(
        request=lambda *args, **kwargs: (_ for _ in ()).throw(Denied())
    )
    client = SimpleNamespace(api_client=SimpleNamespace(rest_client=rest))
    transport.instrument_client(client)
    with (
        transport.tool_context("wb_get_item_rating"),
        transport.capture_http_status() as statuses,
        pytest.raises(Denied),
        transport.request_policy("item_rating", lambda: None),
    ):
        rest.request("GET", "https://example.invalid/rating?token=SECRET")
    assert statuses == [403]
    row = json.loads(transport.read_request_log(datetime.now().astimezone().date()))
    assert row["tool"] == "wb_get_item_rating"
    assert row["error_kind"] == "token_scope"
    assert "SECRET" not in json.dumps(row)


def test_daily_rotation_and_tail_offset_past_start(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))
    for day in ("2026-11-22", "2026-11-23"):
        transport._write_record(
            {"ts": f"{day}T12:00:00+03:00", "path": "/daily", "status": 200, "ms": 1}
        )
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "2026-11-22.jsonl",
        "2026-11-23.jsonl",
    ]
    result = request_log(date(2026, 11, 23), format="jsonl", tail=True, offset=2)
    assert result["jsonl"] == ""
    assert result["matched_rows"] == 1


def test_mcp_summary_and_full_jsonl_are_real_public_modes(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    from wb_mcp.server import create_server

    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))
    transport._write_record(
        {
            "ts": "2026-11-23T12:00:00+03:00",
            "path": "/rating",
            "status": 200,
            "ms": 6953,
            "rate_headers": {"x-ratelimit-limit": "10"},
        }
    )
    mcp = create_server(token="test-token")

    async def run():
        answer = await mcp.call_tool("wb_request_log", {"date": "2026-11-23"})
        assert isinstance(answer, tuple)
        summary = cast(dict[str, Any], answer[1])
        assert summary["p95_ms"] == 6953
        assert (
            len(json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode())
            <= 1024
        )
        answer = await mcp.call_tool(
            "wb_request_log",
            {"date": "2026-11-23", "format": "table", "detail": "full"},
        )
        assert isinstance(answer, tuple)
        table = cast(dict[str, Any], answer[1])
        assert table["rows"][0]["rate_headers"] == {"x-ratelimit-limit": "10"}

    asyncio.run(run())
