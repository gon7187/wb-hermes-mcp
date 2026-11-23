"""Shared response helpers for the versioned Hermes WB scripts."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

try:
    from .wb_mcp_client import MCPClientError, MCPToolError
except ImportError:  # pragma: no cover - direct deployment helper
    from wb_mcp_client import MCPClientError, MCPToolError  # type: ignore[no-redef]


def reporting_today() -> date:
    return datetime.now(ZoneInfo("Europe/Moscow")).date()


class MCPCaller(Protocol):
    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, object] | None = None,
    ) -> dict[str, object]: ...


def call(
    client: MCPCaller,
    tool: str,
    payload: Mapping[str, object] | None = None,
) -> dict[str, object]:
    arguments: dict[str, object] = (
        {"payload": dict(payload)} if payload is not None else {}
    )
    if not tool.startswith(("wb_get_", "wb_list_")):
        raise ValueError("Scheduled readers accept only WB data lookups")
    arguments["detail"] = "full"
    result = client.call_tool(tool, arguments)
    return _complete_result(tool, result)


def _complete_result(tool: str, result: dict[str, object]) -> dict[str, object]:
    """Read only our private local server dumps; never compute totals from a slice."""
    if result.get("truncated") is not True:
        return result
    root = (
        Path(os.getenv("WB_MCP_DUMP_DIR", "~/.local/state/wb-mcp/dumps"))
        .expanduser()
        .resolve()
    )
    raw_path = result.get("dump_path")
    try:
        if not isinstance(raw_path, str):
            raise TypeError("No dump")
        path = Path(raw_path)
        if (
            path.parent.resolve() != root
            or re.fullmatch(
                r"[0-9]{8}T[0-9]{12}Z-" + re.escape(tool) + r"-[0-9a-f]{12}\.json",
                path.name,
            )
            is None
        ):
            raise ValueError("Untrusted dump path")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_size > 128 * 1024 * 1024
            ):
                raise ValueError("Unsafe dump")
            complete = json.load(stream)
        if not isinstance(complete, dict) or complete.get("truncated") is True:
            raise ValueError("Incomplete dump")
        return complete
    except (OSError, ValueError, TypeError):
        raise MCPToolError(kind="response_truncated", retryable=False) from None


def call_with_retry(
    client: MCPCaller,
    tool: str,
    payload: Mapping[str, object] | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = 3,
) -> dict[str, object]:
    """Retry sanitized transient WB failures without replaying mutations."""

    delays = {
        "rate_limited": 65.0,
        "service_unavailable": 15.0,
        "transport_error": 5.0,
    }
    for attempt in range(attempts):
        try:
            return call(client, tool, payload)
        except MCPToolError as error:
            delay = delays.get(error.kind)
            if not error.retryable or delay is None or attempt == attempts - 1:
                raise
            sleep(delay * (attempt + 1))
        except MCPClientError:
            if attempt == attempts - 1:
                raise
            restart = getattr(client, "restart", None)
            if callable(restart):
                restart()
            sleep(5.0 * (attempt + 1))
    raise AssertionError("unreachable")


def mapping(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): item for key, item in value.items()}


def rows(value: object) -> list[dict[str, object]]:
    if not isinstance(value, Sequence) or isinstance(value, str | bytes):
        return []
    return [mapping(item) for item in value if isinstance(item, Mapping)]


def data_rows(result: Mapping[str, object]) -> list[dict[str, object]]:
    return rows(result.get("data"))


def campaign_rows(result: Mapping[str, object]) -> list[dict[str, object]]:
    return rows(result.get("adverts"))


def nested_items(result: Mapping[str, object]) -> list[dict[str, object]]:
    return rows(mapping(result.get("data")).get("items"))


def as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int | float):
        return int(value)
    return default


def as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, int | float):
        return float(value)
    return default
