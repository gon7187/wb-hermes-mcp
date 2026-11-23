"""Process-wide request pacing and allowlisted HTTP evidence for the SDK."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP


class Throttle:
    """Reserve request slots atomically, including callers in other threads."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._next: dict[str, float] = {}
        self._lock = Lock()

    def wait(
        self,
        key: str,
        interval: float,
        sleeper: Callable[[float], None] = sleep,
        deadline: float | None = None,
    ) -> None:
        while True:
            with self._lock:
                now = self._clock()
                slot = max(now, self._next.get(key, now))
                if deadline is not None and slot >= deadline:
                    raise TimeoutError(
                        "The throttle slot exceeds the observation deadline."
                    )
                if slot <= now:
                    self._next[key] = now + interval
                    return
            # A concurrent 429 may extend the deadline while this caller sleeps.
            sleeper(slot - now)

    def defer(self, key: str, seconds: float) -> None:
        with self._lock:
            self._next[key] = max(self._next.get(key, 0), self._clock() + seconds)


THROTTLE = Throttle()
_POLICY: ContextVar[tuple[str, float, bool] | None] = ContextVar(
    "wb_request_policy", default=None
)
_DEADLINE: ContextVar[float | None] = ContextVar(
    "wb_observation_deadline", default=None
)
_LOG_LOCK = Lock()
_RATE_HEADERS = frozenset(
    {
        "retry-after",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
        "x-ratelimit-retry",
    }
)
_UNITS = {"мс": 0.001, "сек": 1, "мин": 60, "ч": 3600}


def interval_for(
    operation: str, method: Callable[..., object], token_type: str = "personal"
) -> float:
    """Read the personal/service token interval from the installed SDK swagger."""
    doc = method.__doc__ or ""
    label = "Базовый" if token_type == "basic" else "Персональный"
    match = re.search(
        rf"\|\s*{label}\s*\|[^|]*\|[^|]*\|\s*([\d.,]+)\s*(мс|сек|мин|ч)", doc
    )
    if match is None:
        match = re.search(
            r"\|\s*\d+\s*(?:мс|сек|мин|ч)\s*\|[^|]*\|\s*([\d.,]+)\s*(мс|сек|мин|ч)",
            doc,
        )
    interval = float(match[1].replace(",", ".")) * _UNITS[match[2]] if match else 0.0
    if operation == "campaign_bids":
        interval = max(interval, 12)
    elif operation == "campaign_stats":
        interval = max(interval, 20)
    elif "cluster" in operation or operation in {
        "minus_phrases",
        "update_minus_phrases",
    }:
        interval = max(interval, 6)
    return interval


@contextmanager
def request_policy(
    operation: str,
    method: Callable[..., object],
    timeout: float | None = None,
    token_type: str = "personal",
) -> Iterator[None]:
    token = _POLICY.set(
        (
            operation,
            interval_for(operation, method, token_type),
            "Персональный" not in (method.__doc__ or ""),
        )
    )
    deadline_token = _DEADLINE.set(
        monotonic() + max(0, timeout) if timeout is not None else None
    )
    try:
        yield
    finally:
        _POLICY.reset(token)
        _DEADLINE.reset(deadline_token)


def retry_after(headers: object) -> float:
    if not isinstance(headers, Mapping):
        return 0
    delays: list[float] = [0]
    for key, value in headers.items():
        if str(key).lower() not in {"retry-after", "x-ratelimit-retry"}:
            continue
        try:
            seconds = float(str(value))
        except ValueError:
            try:
                instant = parsedate_to_datetime(str(value))
                seconds = (instant - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                continue
        if 0 <= seconds < float("inf"):
            delays.append(seconds)
    return max(delays)


def _log_directory() -> Path:
    return Path(
        os.environ.get(
            "WB_REQUEST_LOG_DIR", str(Path.home() / ".local/state/wb-mcp/requests")
        )
    )


def read_request_log(day: date | str) -> str:
    # Parse before constructing a path: the public date can never select another file.
    parsed = date.fromisoformat(day) if isinstance(day, str) else day
    path = _log_directory() / f"{parsed.isoformat()}.jsonl"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _rate_headers(headers: object) -> dict[str, str]:
    if not isinstance(headers, Mapping):
        return {}
    safe: dict[str, str] = {}
    for key, value in headers.items():
        name, text = str(key).lower(), str(value)
        if name in _RATE_HEADERS and re.fullmatch(r"\d+(?:\.\d+)?", text):
            safe[name] = text
        elif name == "retry-after":
            try:
                safe[name] = parsedate_to_datetime(text).isoformat()
            except (ValueError, TypeError, OverflowError):
                pass
    return safe


def _record(
    url: str, method: str, status: object, headers: object, started: float
) -> None:
    endpoint = urlsplit(url)
    now = datetime.now().astimezone()
    record = {
        "ts": now.isoformat(),
        "host": endpoint.hostname,
        "method": method,
        "path": endpoint.path,
        "status": status if type(status) is int else None,
        "ms": round((monotonic() - started) * 1000, 3),
        "rate_headers": _rate_headers(headers),
    }
    try:
        with _LOG_LOCK:
            directory = _log_directory()
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = directory / f"{now.date().isoformat()}.jsonl"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as output:
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        # A completed money transfer must not become a failed write because disk logging failed.
        logging.getLogger(__name__).error("WB request evidence could not be persisted.")


def instrument_client(client: object) -> None:
    """Wrap the SDK HTTP boundary once; request/response bodies never enter the log."""
    api = getattr(client, "api_client", None)
    rest = getattr(api, "rest_client", None)
    request = getattr(rest, "request", None)
    if (
        rest is None
        or not callable(request)
        or getattr(rest, "_wb_instrumented", False)
    ):
        return
    pool = getattr(rest, "pool_manager", None)
    pool_options = getattr(pool, "connection_pool_kw", None)
    if isinstance(pool_options, dict):
        # urllib3 must not silently replay even GET mutations (WB start is a GET).
        pool_options["retries"] = False

    def observed(method: str, url: str, *args: object, **kwargs: object) -> object:
        policy = _POLICY.get()
        endpoint = urlsplit(url)
        operation, interval, shared = (
            policy if policy is not None else (endpoint.path, 0.0, False)
        )
        bucket = (
            "clusters"
            if "cluster" in operation
            or operation in {"minus_phrases", "update_minus_phrases"}
            else ("shared" if shared else endpoint.path)
        )
        key = f"{endpoint.hostname}:{bucket}"
        deadline = _DEADLINE.get()
        THROTTLE.wait(key, interval, deadline=deadline)
        started = monotonic()
        if deadline is not None:
            remaining = deadline - started
            if remaining <= 0:
                raise TimeoutError("The observation deadline expired.")
            kwargs["_request_timeout"] = remaining
        response = None
        try:
            response = request(method, url, *args, **kwargs)
            return response
        except Exception as error:
            response = error
            raise
        finally:
            headers = getattr(response, "headers", {})
            status = getattr(response, "status", None)
            if status == 429:
                THROTTLE.defer(key, retry_after(headers))
            _record(url, method, status, headers, started)

    rest.request = observed
    rest._wb_instrumented = True


def register_request_log(mcp: FastMCP) -> None:
    from .server import READ_ANNOTATIONS, PayloadModel, SafeFastMCP

    class RequestLogInput(PayloadModel):
        date: date

    @mcp.tool(
        name="wb_request_log", annotations=READ_ANNOTATIONS, structured_output=True
    )
    def wb_request_log(date: date) -> dict[str, object]:
        """Read local JSONL HTTP evidence for a date (YYYY-MM-DD), without credentials."""
        return {"date": date.isoformat(), "jsonl": read_request_log(date)}

    if isinstance(mcp, SafeFastMCP):
        mcp.register_root_input("wb_request_log", RequestLogInput)
