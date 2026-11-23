"""Durable deposit claims and evidence-based write outcomes."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .gateway import WBError

TOOL_DEADLINE: ContextVar[float | None] = ContextVar("wb_write_deadline", default=None)
STATUS_WAIT_LIMIT: ContextVar[float] = ContextVar("wb_status_wait_limit", default=60)


def remaining_seconds() -> float:
    deadline = TOOL_DEADLINE.get()
    return max(0, deadline - time.monotonic()) if deadline is not None else 50


def redact(value: Any) -> Any:
    token = os.getenv("WB_API_TOKEN", "")
    if isinstance(value, str):
        return value.replace(token, "[REDACTED]") if token else value
    if isinstance(value, dict):
        return {redact(k): redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def rows(value: object) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    if isinstance(value, dict):
        for key in (
            "adverts",
            "items",
            "data",
            "cards",
            "listGoods",
            "stocks",
            "orders",
        ):
            if key in value:
                return rows(value[key])
    return []


def minus_pairs(
    result: dict[str, object], requested: list[dict[str, Any]]
) -> dict[str, object]:
    found = {}
    for item in rows(result):
        key = (item.get("campaign_id", item.get("advert_id")), item.get("nm_id"))
        phrases = item.get("norm_queries", item.get("phrases"))
        if isinstance(phrases, list):
            found[key] = phrases
    pairs, missing = [], []
    for pair in requested:
        key = (pair["campaign_id"], pair["nm_id"])
        if key in found:
            pairs.append({**pair, "phrases": found[key]})
        else:
            missing.append(pair)
    return {
        **result,
        "pairs": pairs,
        "missing_pairs": missing,
        "fetched_at": datetime.now(UTC).isoformat(),
    }


class WriteLedger:
    def __init__(self, path: str | Path | None = None):
        target = Path(
            path
            or os.getenv("WB_MCP_STATE_DB", "~/.local/state/wb-mcp/changes.sqlite3")
        ).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = target
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS deposits (key TEXT PRIMARY KEY, payload TEXT NOT NULL, result TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS journal (ts TEXT, confirmation_id TEXT, operation TEXT, payload TEXT, result TEXT)"
            )
        target.chmod(0o600)

    def connect(self):
        return sqlite3.connect(self.path, timeout=1)

    def claim(
        self, key: str, payload: Mapping[str, object]
    ) -> dict[str, object] | None:
        fingerprint = json.dumps(dict(payload), sort_keys=True)
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO deposits VALUES (?, ?, NULL)", (key, fingerprint)
            ).rowcount
            if inserted:
                return None
            previous = db.execute(
                "SELECT payload, result FROM deposits WHERE key=?", (key,)
            ).fetchone()
        assert previous is not None
        if previous[0] != fingerprint:
            return {"ok": False, "status": "idempotency_conflict", "verified": False}
        result = json.loads(previous[1]) if previous[1] else None
        verified = bool(result and result.get("verified"))
        status = (
            "already_applied"
            if verified
            else "failed_not_applied"
            if result and result.get("status") == "failed_not_applied"
            else "pending"
        )
        return {
            "ok": status != "failed_not_applied",
            "status": status,
            "previous_result": result,
            "verified": verified,
            "pending": status == "pending",
        }

    def release_unsent(self, key: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM deposits WHERE key=? AND result IS NULL", (key,))

    def finish(self, key: str, result: dict[str, object]) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE deposits SET result=? WHERE key=?",
                (json.dumps(redact(result), default=str), key),
            )

    def record(
        self,
        confirmation_id: str,
        operation: str,
        payload: Mapping[str, object],
        result: dict[str, object],
    ) -> None:
        with self.connect() as db:
            db.execute(
                "DELETE FROM journal WHERE confirmation_id=?", (confirmation_id,)
            )
            db.execute(
                "INSERT INTO journal VALUES (?, ?, ?, ?, ?)",
                (
                    datetime.now(UTC).isoformat(),
                    confirmation_id,
                    operation,
                    json.dumps(redact(dict(payload)), default=str),
                    json.dumps(redact(result), default=str),
                ),
            )

    def lookup(
        self, confirmation_id: str
    ) -> tuple[str, dict[str, object], dict[str, object]] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT operation, payload, result FROM journal WHERE confirmation_id=?",
                (confirmation_id,),
            ).fetchone()
        return (row[0], json.loads(row[1]), json.loads(row[2])) if row else None

    def journal(self, date_from: str, date_to: str) -> list[dict[str, object]]:
        with self.connect() as db:
            entries = db.execute(
                "SELECT ts, confirmation_id, operation, payload, result FROM journal WHERE substr(ts,1,10) BETWEEN ? AND ? ORDER BY ts",
                (date_from, date_to),
            ).fetchall()
        output = []
        for ts, cid, op, payload_json, result_json in entries:
            payload, result = json.loads(payload_json), json.loads(result_json)
            ids = {
                r.get("campaign_id")
                for r in rows(payload.get("campaigns", payload.get("bids")))
            }
            if payload.get("campaign_id") is not None:
                ids.add(payload["campaign_id"])
            for campaign_id in sorted(i for i in ids if isinstance(i, int)) or [None]:
                output.append(
                    {
                        "ts": ts,
                        "confirmation_id": cid,
                        "action": op,
                        "campaign_id": campaign_id,
                        "before": campaign_evidence(result.get("before"), campaign_id),
                        "after": campaign_evidence(result.get("readback"), campaign_id),
                        "verified": result.get("verified", False),
                        "status": result.get("status"),
                    }
                )
        return output


def campaign_evidence(value: object, campaign_id: object) -> object:
    if isinstance(value, dict) and "campaign_id" in value:
        return value if value["campaign_id"] == campaign_id else None
    candidates = rows(value)
    if candidates:
        return [
            r
            for r in candidates
            if r.get("id", r.get("campaign_id", r.get("advert_id"))) == campaign_id
        ]
    return value


class WriteExecutor:
    def __init__(self, gateway: Any, ledger: WriteLedger):
        self.gateway, self.ledger = gateway, ledger

    def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        try:
            if remaining_seconds() <= 0:
                return {"error": {"kind": "deadline_exceeded"}}
            reader = getattr(self.gateway, "read_once", None)
            response = (
                reader(operation, payload, timeout_sec=remaining_seconds())
                if callable(reader)
                else self.gateway.read(operation, payload)
            )
            return (
                response
                if isinstance(response, dict)
                else {"error": {"kind": "invalid_readback"}}
            )
        except WBError as error:
            return {"error": error.as_dict()}

    def write(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        if remaining_seconds() <= 1:
            raise WBError(
                operation=operation,
                kind="deadline_exceeded",
                message="Write was not sent before the tool deadline",
                retryable=False,
            )
        writer = getattr(self.gateway, "write_once", None)
        response = (
            writer(operation, payload, timeout_sec=max(0.1, remaining_seconds() - 1))
            if callable(writer)
            else self.gateway.write(operation, payload)
        )
        return response if isinstance(response, dict) else {"data": response}

    def apply(
        self, operation: str, payload: Mapping[str, object], confirmation_id: str
    ) -> dict[str, object]:
        raw = dict(payload)
        before: dict[str, object] = {}
        key = str(raw.pop("idempotency_key", ""))
        if operation == "deposit_campaign_budget":
            previous = self.ledger.claim(key, raw)
            if previous is not None:
                return previous
            before = self.read("campaign_budget", {"campaign_id": raw["campaign_id"]})
            if not isinstance(before.get("total"), (int, float)):
                result = {
                    "ok": False,
                    "status": "failed_not_applied",
                    "verified": False,
                    "before": before,
                }
                self.ledger.finish(key, result)
                return result
        if operation == "update_placements":
            before = self.read(
                "list_campaigns",
                {
                    "campaign_ids": [
                        r["campaign_id"] for r in rows(raw.get("campaigns"))
                    ]
                },
            )
        elif operation not in {
            "deposit_campaign_budget",
            "start_campaign",
            "pause_campaign",
            "stop_campaign",
        }:
            before = self.generic_readback(operation, raw, None)
        if remaining_seconds() <= 2:
            result = {
                "ok": False,
                "status": "not_attempted",
                "verified": False,
                "confirmation_id": confirmation_id,
            }
            if key:
                self.ledger.release_unsent(key)
            return result
        # Persist before sending: a dropped RPC or process crash can never replay this write.
        self.ledger.record(
            confirmation_id,
            operation,
            payload,
            {
                "ok": True,
                "status": "pending",
                "verified": False,
                "pending_id": confirmation_id,
                "before": before,
            },
        )
        error, response = None, None
        try:
            writer = getattr(self.gateway, "write_once", None)
            response = (
                writer(operation, raw, timeout_sec=max(0.1, remaining_seconds() - 1))
                if callable(writer)
                else self.gateway.write(operation, raw)
            )
        except WBError as caught:
            error = caught.as_dict()
        result: dict[str, object] = {
            "ok": True,
            "status": "applied_unverified",
            "operation": operation,
            "confirmation_id": confirmation_id,
            "verified": False,
            "result": response,
            "before": before,
        }
        if error:
            result["write_error"] = error
        if operation == "deposit_campaign_budget":
            after = self.read("campaign_budget", {"campaign_id": raw["campaign_id"]})
            a, b = after.get("total"), before.get("total")
            delta = (
                a - b
                if isinstance(a, (int, float)) and isinstance(b, (int, float))
                else None
            )
            verified = delta == raw["amount"]
            result.update(
                status="applied_verified" if verified else "applied_unverified",
                verified=verified,
                before=before,
                readback=after,
                verification={
                    "before": b,
                    "after": a,
                    "delta": delta,
                    "delta_expected": raw["amount"],
                },
            )
            result["ok"] = result["status"] != "failed_not_applied"
            self.ledger.finish(key, result)
        elif operation in {"start_campaign", "pause_campaign", "stop_campaign"}:
            result.update(self.wait_status(operation, raw, confirmation_id))
        elif operation == "update_placements":
            requested = rows(raw.get("campaigns"))
            current = self.read(
                "list_campaigns",
                {"campaign_ids": [r["campaign_id"] for r in requested]},
            )
            observed = [
                {
                    "campaign_id": r.get("id"),
                    **r.get("settings", {}).get("placements", {}),
                }
                for r in rows(current)
            ]
            verified = all(
                any(
                    v.get("campaign_id") == r["campaign_id"]
                    and all(v.get(z) == r[z] for z in ("search", "recommendations"))
                    for v in observed
                )
                for r in requested
            )
            result.update(
                status="applied_verified" if verified else "applied_unverified",
                verified=verified,
                readback=observed[0] if len(observed) == 1 else observed,
            )
        else:
            result["readback"] = self.generic_readback(operation, raw, response)
            verified = verify_generic(operation, raw, result["readback"])
            result.update(
                verified=verified,
                status="applied_verified" if verified else "applied_unverified",
            )
            if not verified:
                result["verification_reason"] = (
                    "Readback did not establish an exact field match"
                )
            if operation == "rename_campaign":
                matches = [
                    r
                    for r in rows(result["readback"])
                    if r.get("id") == raw["campaign_id"]
                ]
                verified = bool(
                    matches
                    and matches[0].get("settings", {}).get("name") == raw["name"]
                )
                result.update(
                    verified=verified,
                    status="applied_verified" if verified else "applied_unverified",
                )
        self.ledger.record(confirmation_id, operation, payload, result)
        return result

    def wait_status(
        self, operation: str, raw: Mapping[str, object], confirmation_id: str
    ) -> dict[str, object]:
        result: dict[str, object] = {"ok": True, "operation": operation}
        expected = {"start_campaign": 9, "pause_campaign": 11, "stop_campaign": 7}[
            operation
        ]
        observed = None
        started = time.monotonic()
        deadline = min(
            started + STATUS_WAIT_LIMIT.get(), TOOL_DEADLINE.get() or started + 50
        )
        counts: dict[str, object] = {}
        for _ in range(13):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            observed = None
            reader = getattr(self.gateway, "read_once", None)
            try:
                response = (
                    reader("campaign_counts", {}, timeout_sec=remaining)
                    if callable(reader)
                    else self.read("campaign_counts", {})
                )
                counts = response if isinstance(response, dict) else {}
            except WBError as error:
                counts = {"error": error.as_dict()}
            for group in rows(counts):
                for advert in rows(group.get("advert_list")):
                    if advert.get("advertId", advert.get("id")) == raw["campaign_id"]:
                        observed = group.get("status")
            remaining = deadline - time.monotonic()
            if observed == expected or remaining <= 0:
                break
            time.sleep(min(5, remaining))
        waited = round(time.monotonic() - started, 3)
        result.update(
            status="applied_verified" if observed == expected else "pending",
            verified=observed == expected,
            observed_status=observed,
            waited_sec=waited,
            wait_status={"expected": expected, "timeout_sec": 60},
            pending_id=confirmation_id,
            readback=counts,
        )
        return result

    def generic_readback(
        self, operation: str, raw: dict[str, object], response: object
    ) -> dict[str, object]:
        if operation in {"update_cards", "save_media"}:
            ids = (
                [r.get("nmID", r.get("nm_id")) for r in rows(raw.get("cards"))]
                if operation == "update_cards"
                else [raw["nm_id"]]
            )
            cards, errors = [], []
            for nm_id in ids:
                observed = self.read(
                    "list_cards",
                    {
                        "settings": {
                            "cursor": {"limit": 100},
                            "filter": {"withPhoto": -1, "textSearch": str(nm_id)},
                        }
                    },
                )
                cards.extend(rows(observed))
                if observed.get("error"):
                    errors.append(observed["error"])
            return {"cards": cards, "errors": errors}
        if operation == "set_prices":
            goods, errors = [], []
            for item in rows(raw.get("items")):
                observed = self.read(
                    "list_prices", {"limit": 1000, "filter_nm_id": item["nmID"]}
                )
                goods.extend(rows(observed))
                if observed.get("error"):
                    errors.append(observed["error"])
            return {"items": goods, "errors": errors}
        if operation == "set_stocks":
            return self.read(
                "get_stocks",
                {
                    "warehouse_id": raw["warehouse_id"],
                    "chrt_ids": [r["chrtId"] for r in rows(raw.get("stocks"))],
                },
            )
        if operation.endswith("warehouse"):
            return self.read("list_warehouses", {})
        if operation == "cancel_order":
            return self.read("get_order_statuses", {"order_ids": [raw["order_id"]]})
        if "supply" in operation:
            if raw.get("supply_id"):
                return self.read("get_supply", {"supply_id": raw["supply_id"]})
            if isinstance(response, dict) and response.get("id"):
                return self.read("get_supply", {"supply_id": response["id"]})
            return self.read("list_supplies", {"limit": 1000, "next": 0})
        if operation in {"reply_feedback", "reply_question"}:
            return self.read(
                "feedbacks" if operation == "reply_feedback" else "questions",
                {"is_answered": True, "take": 100, "skip": 0},
            )
        if operation == "send_chat_message":
            return self.read("chat_events", {})
        if operation == "start_report":
            return self.read("report_status", {})
        if operation in {"update_cluster_bids", "reset_cluster_bids"}:
            return self.read(
                "cluster_bids",
                {
                    "items": [
                        {"campaign_id": r["campaign_id"], "nm_id": r["nm_id"]}
                        for r in rows(raw.get("bids"))
                    ]
                },
            )
        if raw.get("campaign_id"):
            return self.read("get_campaign", {"campaign_id": raw["campaign_id"]})
        return self.read("list_campaigns", {})


def matches_fields(expected: object, observed: object) -> bool:
    if isinstance(expected, dict):
        return isinstance(observed, dict) and all(
            k in observed and matches_fields(v, observed[k])
            for k, v in expected.items()
        )
    return expected == observed


def verify_generic(
    operation: str, payload: dict[str, object], readback: object
) -> bool:
    observed = rows(readback)
    if operation == "update_cards":
        requested = rows(payload.get("cards"))
        return bool(requested) and all(
            any(matches_fields(r, v) for v in observed) for r in requested
        )
    if operation == "set_stocks":
        requested = rows(payload.get("stocks"))
        return bool(requested) and all(
            any(
                v.get("chrtId") == r.get("chrtId")
                and v.get("amount") == r.get("amount")
                for v in observed
            )
            for r in requested
        )
    if operation == "set_prices":
        requested = rows(payload.get("items"))
        for item in requested:
            match = next(
                (v for v in observed if v.get("nmID") == item.get("nmID")), None
            )
            if match is None or (
                "discount" in item and match.get("discount") != item["discount"]
            ):
                return False
            if "price" in item:
                prices = [r.get("price") for r in rows(match.get("sizes"))] or [
                    match.get("price")
                ]
                if not all(p == item["price"] for p in prices):
                    return False
        return bool(requested)
    if operation == "save_media":
        card = next((v for v in observed if v.get("nmID") == payload["nm_id"]), None)
        return bool(
            card
            and [p.get("big") for p in rows(card.get("photos"))]
            == payload["media_urls"]
        )
    return False
