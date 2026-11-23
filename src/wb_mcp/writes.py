"""Durable deposit claims and evidence-based write outcomes."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any
from zoneinfo import ZoneInfo

from . import transport
from .gateway import WBError

TOOL_DEADLINE: ContextVar[float | None] = ContextVar("wb_write_deadline", default=None)
_JOURNAL_LOCK = Lock()
_WRITE_HTTP_STATUS: ContextVar[int | None] = ContextVar(
    "wb_write_http_status", default=None
)
_READBACK_TS: ContextVar[str | None] = ContextVar("wb_readback_ts", default=None)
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
        self._cleanup_day: str | None = None
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS deposits (key TEXT PRIMARY KEY, payload TEXT NOT NULL, result TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS journal (ts TEXT, confirmation_id TEXT, operation TEXT, payload TEXT, result TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS write_receipts (ts TEXT, confirmation_id TEXT PRIMARY KEY, operation TEXT, payload TEXT, result TEXT)"
            )
            db.execute(
                "INSERT OR IGNORE INTO write_receipts SELECT ts, confirmation_id, operation, payload, result FROM journal"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS journal_metadata (key TEXT PRIMARY KEY, value TEXT)"
            )
            earliest = (
                db.execute("SELECT min(ts) FROM journal").fetchone()[0]
                or datetime.now(UTC).isoformat()
            )
            db.execute(
                "INSERT OR IGNORE INTO journal_metadata VALUES ('started_at', ?)",
                (earliest,),
            )
            db.execute(
                "INSERT OR IGNORE INTO journal_metadata VALUES ('guaranteed_since', ?)",
                (datetime.now(UTC).isoformat(),),
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS journal_time ON journal(julianday(ts))"
            )
            db.execute("CREATE INDEX IF NOT EXISTS receipt_time ON write_receipts(ts)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS deposit_retention (key TEXT PRIMARY KEY, retention_since TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO deposit_retention SELECT key, ? FROM deposits",
                (datetime.now(UTC).isoformat(),),
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS deposit_retention_time ON deposit_retention(retention_since)"
            )
        target.chmod(0o600)
        self.cleanup()

    def connect(self):
        return sqlite3.connect(self.path, timeout=1)

    def claim(
        self, key: str, payload: Mapping[str, object]
    ) -> dict[str, object] | None:
        fingerprint = json.dumps(dict(payload), sort_keys=True)
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO deposits VALUES (?, ?, NULL)",
                (key, fingerprint),
            ).rowcount
            if inserted:
                db.execute(
                    "INSERT OR REPLACE INTO deposit_retention VALUES (?, ?)",
                    (key, datetime.now(UTC).isoformat()),
                )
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
            "sent": False,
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
            previous = db.execute(
                "SELECT ts, result FROM write_receipts WHERE confirmation_id=?",
                (confirmation_id,),
            ).fetchone()
            ts = previous[0] if previous else datetime.now(UTC).isoformat()
            cutoff = datetime.now(UTC) - timedelta(days=180)
            if datetime.fromisoformat(ts) < cutoff:
                return  # Expired confirmations remain guarded by their minimal receipt.
            evidence = dict(result)
            if previous:
                old = json.loads(previous[1])
                evidence["replay_count"] = old.get("replay_count", 0) + bool(
                    result.get("replayed_result")
                )
                if result.get("replayed_result"):
                    evidence["last_replayed_at"] = datetime.now(UTC).isoformat()
                for key in (
                    "before",
                    "http_status",
                    "write_error",
                    "readback_ts",
                    "sent",
                ):
                    if key not in evidence and key in old:
                        evidence[key] = old[key]
            values = (
                ts,
                confirmation_id,
                operation,
                json.dumps(redact(dict(payload)), default=str),
                json.dumps(redact(evidence), default=str),
            )
            db.execute(
                "DELETE FROM journal WHERE confirmation_id=?", (confirmation_id,)
            )
            db.execute("INSERT INTO journal VALUES (?, ?, ?, ?, ?)", values)
            db.execute(
                "INSERT OR REPLACE INTO write_receipts VALUES (?, ?, ?, ?, ?)", values
            )
        entry = journal_entry(ts, confirmation_id, operation, dict(payload), evidence)
        now = datetime.now(ZoneInfo("Europe/Moscow"))
        path = self.path.parent / f"changes-journal-{now.date().isoformat()}.jsonl"
        entry["recorded_at"] = now.isoformat()
        try:
            with _JOURNAL_LOCK:
                descriptor = os.open(
                    path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
                )
                with os.fdopen(descriptor, "a", encoding="utf-8") as output:
                    output.write(
                        json.dumps(redact(entry), ensure_ascii=False, default=str)
                        + "\n"
                    )
        except OSError:
            # SQLite committed first and remains the authoritative mutation evidence.
            with self.connect() as db:
                db.execute(
                    "INSERT OR REPLACE INTO journal_metadata VALUES ('export_warning', 'Daily file export failed; SQLite history remains authoritative')"
                )
        self.cleanup(force=False)

    def lookup(
        self, confirmation_id: str
    ) -> tuple[str, dict[str, object], dict[str, object]] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT operation, payload, result FROM write_receipts WHERE confirmation_id=?",
                (confirmation_id,),
            ).fetchone()
        return (row[0], json.loads(row[1]), json.loads(row[2])) if row else None

    def cleanup(self, *, force: bool = True) -> None:
        """Expire evidence, retaining minimal receipts and financial key fingerprints."""
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        if not force and self._cleanup_day == today.isoformat():
            return
        cutoff_day = today - timedelta(days=179)
        cutoff = (
            datetime.combine(cutoff_day, datetime.min.time(), ZoneInfo("Europe/Moscow"))
            .astimezone(UTC)
            .isoformat()
        )
        with self.connect() as db:
            db.execute(
                "DELETE FROM journal WHERE julianday(ts) < julianday(?)", (cutoff,)
            )
            expired = {
                "ok": False,
                "status": "history_expired",
                "verified": False,
                "history_expired": True,
                "message": "Historical evidence expired; execution receipt retained to prevent replay",
            }
            db.execute(
                "UPDATE write_receipts SET payload='{}', result=? WHERE ts < ? AND payload != '{}'",
                (json.dumps(expired), cutoff),
            )
            for key, result_json in db.execute(
                "SELECT d.key, d.result FROM deposits d JOIN deposit_retention r ON d.key=r.key WHERE r.retention_since < ? AND d.result IS NOT NULL",
                (cutoff,),
            ).fetchall():
                db.execute(
                    "UPDATE deposits SET result=? WHERE key=?",
                    (json.dumps(archived_result(json.loads(result_json))), key),
                )
                db.execute(
                    "UPDATE deposit_retention SET retention_since=? WHERE key=?",
                    (datetime.now(UTC).isoformat(), key),
                )
        for path in self.path.parent.glob("changes-journal-????-??-??.jsonl"):
            if path.stem.removeprefix("changes-journal-") < cutoff_day.isoformat():
                path.unlink(missing_ok=True)
        self._cleanup_day = today.isoformat()

    def query_journal(
        self,
        date_from: str,
        date_to: str,
        *,
        campaign_id: int | None = None,
        operation: str | None = None,
        verified: bool | None = None,
        limit: int = 100,
        offset: int = 0,
        format: str = "full",
        timezone: str = "Europe/Moscow",
    ) -> dict[str, Any]:
        zone = ZoneInfo(timezone)
        start = datetime.combine(
            date.fromisoformat(date_from), datetime.min.time(), zone
        )
        end = datetime.combine(
            date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time(), zone
        )
        self.cleanup(force=False)
        clauses = ["julianday(ts) >= julianday(?)", "julianday(ts) < julianday(?)"]
        arguments: list[object] = [start.isoformat(), end.isoformat()]
        if operation is not None:
            clauses.append("operation=?")
            arguments.append(operation)
        if verified is not None:
            clauses.append("coalesce(json_extract(result, '$.verified'), 0)=?")
            arguments.append(int(verified))
        if campaign_id is not None:
            clauses.append(
                "(json_extract(payload, '$.campaign_id')=? OR EXISTS (SELECT 1 FROM json_each(coalesce(json_extract(payload, '$.campaigns'), json_extract(payload, '$.bids'), '[]')) WHERE json_extract(value, '$.campaign_id')=?))"
            )
            arguments.extend([campaign_id, campaign_id])
        where = " AND ".join(clauses)
        with self.connect() as db:
            total = db.execute(
                f"SELECT count(*) FROM journal WHERE {where}", arguments
            ).fetchone()[0]
            entries = db.execute(
                f"SELECT ts, confirmation_id, operation, payload, result FROM journal WHERE {where} ORDER BY julianday(ts), confirmation_id LIMIT ? OFFSET ?",
                [*arguments, limit, offset],
            ).fetchall()
            started = db.execute(
                "SELECT value FROM journal_metadata WHERE key='started_at'"
            ).fetchone()[0]
            export_warning = db.execute(
                "SELECT value FROM journal_metadata WHERE key='export_warning'"
            ).fetchone()
            guaranteed = db.execute(
                "SELECT value FROM journal_metadata WHERE key='guaranteed_since'"
            ).fetchone()[0]
        selected = [
            journal_entry(ts, cid, op, json.loads(payload), json.loads(result))
            for ts, cid, op, payload, result in entries
        ]
        return {
            "changes": rollback_entries(selected, campaign_id)
            if format == "rollback"
            else selected,
            "journal_started_at": started,
            "history_guaranteed_since": guaranteed,
            "export_warning": export_warning[0] if export_warning else None,
            "note": f"История WB не откатывается автоматически; записи до {started} не восстанавливаются — WB не хранит историю настроек. Полнота аудита гарантирована с {guaranteed}; более ранние импортированные записи могут быть неполными. История хранится 180 дней; минимальные квитанции защиты от повторной записи сохраняются отдельно.",
            "timezone": timezone,
            "total_rows": total,
            "returned_rows": len(selected),
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(selected) < total,
            "file_pattern": str(self.path.parent / "changes-journal-YYYY-MM-DD.jsonl"),
        }

    def journal(self, date_from: str, date_to: str) -> list[dict[str, object]]:
        return self.query_journal(date_from, date_to)["changes"]


def archived_result(result: dict[str, Any]) -> dict[str, Any]:
    return {key: result.get(key) for key in ("ok", "status", "verified")} | {
        "evidence_expired": True
    }


def journal_entry(
    ts: str, cid: str, operation: str, payload: dict[str, Any], result: dict[str, Any]
) -> dict[str, Any]:
    ids = {
        r.get("campaign_id")
        for r in rows(payload.get("campaigns", payload.get("bids")))
    }
    if payload.get("campaign_id") is not None:
        ids.add(payload["campaign_id"])
    ids = sorted(i for i in ids if isinstance(i, int))
    previous = result.get("previous_result")
    evidence = previous if isinstance(previous, dict) else result
    before, after = evidence.get("before"), evidence.get("readback")
    deduplicated = "previous_result" in result
    if deduplicated:
        before, after = None, None
    if operation == "deposit_campaign_budget":
        before = (
            {"budget": before.get("total")}
            if isinstance(before, dict) and "total" in before
            else None
        )
        after = (
            {"budget": after.get("total")}
            if isinstance(after, dict) and "total" in after
            else None
        )
    if (
        operation in {"start_campaign", "pause_campaign", "stop_campaign"}
        and len(ids) == 1
    ):
        before = status_evidence(before, ids[0])
        after = status_evidence(after, ids[0])
    error = result.get("write_error", result.get("readback_error", result.get("error")))
    return {
        "ts": ts,
        "confirmation_id": cid,
        "idempotency_key": payload.get("idempotency_key"),
        "operation": operation,
        "action": operation,
        "campaign_ids": ids,
        "campaign_id": ids[0] if len(ids) == 1 else None,
        "nm_id": payload.get("nm_id"),
        "bid_targets": [
            {
                k: r[k]
                for k in ("campaign_id", "nm_id", "placement", "norm_query")
                if k in r
            }
            for r in payload.get("bids", [])
        ],
        "before": before,
        "after": after,
        "verified": result.get("verified") is True,
        "readback_ts": None if deduplicated else evidence.get("readback_ts"),
        "http_status": None if deduplicated else evidence.get("http_status"),
        "sent": False if deduplicated else result.get("sent"),
        "original_confirmation_id": evidence.get("confirmation_id")
        if deduplicated
        else None,
        "error_kind": error.get("kind") if isinstance(error, dict) else None,
        "status": result.get("status"),
        "replayed_result": result.get("replayed_result", False),
        "replay_count": result.get("replay_count", 0),
        "last_replayed_at": result.get("last_replayed_at"),
        "event_type": "deduplicated" if "previous_result" in result else "mutation",
        "readback_note": None
        if evidence.get("readback_ts")
        else "Legacy or unavailable readback timestamp; no timestamp inferred",
    }


def status_evidence(value: object, campaign_id: int) -> dict[str, object] | None:
    for group in rows(value):
        if any(
            r.get("advertId", r.get("id")) == campaign_id
            for r in rows(group.get("advert_list"))
        ):
            return {"status": group.get("status")}
    return None


def rollback_entries(
    entries: list[dict[str, Any]], campaign_id: int | None = None
) -> list[dict[str, Any]]:
    output = []
    for entry in entries:
        if entry["event_type"] == "deduplicated" or entry.get("sent") is False:
            continue
        if entry["before"] is not None and entry["before"] == entry["after"]:
            continue
        for cid in entry["campaign_ids"] or [None]:
            if campaign_id is not None and cid != campaign_id:
                continue
            common = {
                "campaign_id": cid,
                "source_ts": entry["ts"],
                "confirmation_id": entry["confirmation_id"],
                "automatic": False,
            }
            if entry["operation"] == "deposit_campaign_budget":
                output.append(
                    {
                        **common,
                        "action": "manual_budget_review",
                        "reason": "Budget deposits have no automatic inverse; manually review WB budget and contact support if needed",
                    }
                )
                continue
            if (
                entry["verified"]
                and entry["before"] is not None
                and entry["after"] is not None
            ):
                restore = observed_restore(entry, cid)
                if restore is not None:
                    if restore.get("no_change"):
                        continue
                    output.append({**common, **restore, "requires_plan_apply": True})
                    continue
            output.append(
                {
                    **common,
                    "action": "manual_review",
                    "reason": "No verified reversible material change is established from before/after readbacks",
                    "observed_before": campaign_evidence(entry["before"], cid),
                }
            )
    return output


def observed_restore(entry: dict[str, Any], cid: object) -> dict[str, object] | None:
    operation = entry["operation"]
    if operation == "update_placements":
        before = one_campaign(entry["before"], cid)
        after = one_campaign(entry["after"], cid)
        if before and after:
            old = before.get("settings", {}).get("placements", before)
            new = after.get("settings", {}).get("placements", after)
            restore = {
                z: old[z]
                for z in ("search", "recommendations")
                if type(old.get(z)) is bool
                and type(new.get(z)) is bool
                and old[z] != new[z]
            }
            if not restore and all(
                type(old.get(z)) is bool and old.get(z) == new.get(z)
                for z in ("search", "recommendations")
            ):
                return {"no_change": True}
            target = {**new, **restore}
            if restore and any(
                target.get(z) is True for z in ("search", "recommendations")
            ):
                return {"action": "placements", "restore": restore}
    elif operation in {"merge_minus_phrases", "set_minus_phrases"}:
        old, new = entry["before"].get("phrases"), entry["after"].get("phrases")
        if isinstance(old, list) and isinstance(new, list) and set(old) == set(new):
            return {"no_change": True}
        if isinstance(old, list) and isinstance(new, list) and set(old) != set(new):
            return {
                "action": "minus_phrases",
                "nm_id": entry["nm_id"],
                "restore": {"mode": "replace", "confirm_replace": True, "phrases": old},
            }
    elif operation in {"start_campaign", "pause_campaign"}:
        old, new = entry["before"].get("status"), entry["after"].get("status")
        if old in (9, 11) and new in (9, 11) and old != new:
            return {
                "action": "campaign",
                "restore": {"action": "start" if old == 9 else "pause"},
            }
    elif operation in {"update_bids", "update_cluster_bids"}:
        old, new = bid_facts(entry["before"], cid), bid_facts(entry["after"], cid)
        restore = []
        for target in entry["bid_targets"]:
            if target.get("campaign_id", cid) != cid:
                continue
            zones = (
                ("search", "recommendations")
                if target.get("placement") == "combined"
                else (target.get("norm_query", target.get("placement")),)
            )
            for zone in zones:
                key = (target.get("nm_id"), zone)
                if (
                    type(old.get(key)) is int
                    and type(new.get(key)) is int
                    and old[key] != new[key]
                ):
                    row = {"nm_id": key[0], "bid_rub": round(old[key] / 100, 2)}
                    row[
                        "norm_query"
                        if operation == "update_cluster_bids"
                        else "placement"
                    ] = zone
                    if operation == "update_cluster_bids":
                        row["campaign_id"] = cid
                    restore.append(row)
        if restore:
            return {
                "action": "cluster_bids"
                if operation == "update_cluster_bids"
                else "bids",
                "restore": {"bids": restore},
                "blocker": "Fresh minimum and placement validation is required when creating the rollback plan",
            }
    return None


def one_campaign(value: object, cid: object) -> dict[str, Any] | None:
    scoped = campaign_evidence(value, cid)
    return (
        scoped[0]
        if isinstance(scoped, list) and scoped
        else scoped
        if isinstance(scoped, dict)
        else None
    )


def bid_facts(value: object, cid: object) -> dict[tuple[object, object], int]:
    facts = {}
    campaign = one_campaign(value, cid)
    if campaign:
        for nm in campaign.get("nm_settings", []):
            for zone, amount in nm.get("bids_kopecks", {}).items():
                if type(amount) is int:
                    facts[(nm.get("nm_id"), zone)] = amount
    if isinstance(value, dict):
        for row in value.get("bids", []):
            if (
                row.get("advert_id", row.get("campaign_id")) == cid
                and type(row.get("bid_kopecks")) is int
            ):
                facts[(row.get("nm_id"), row.get("norm_query"))] = row["bid_kopecks"]
    return facts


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

    @property
    def last_http_status(self) -> int | None:
        return _WRITE_HTTP_STATUS.get()

    @last_http_status.setter
    def last_http_status(self, value: int | None) -> None:
        _WRITE_HTTP_STATUS.set(value)

    @property
    def last_readback_ts(self) -> str | None:
        return _READBACK_TS.get()

    @last_readback_ts.setter
    def last_readback_ts(self, value: str | None) -> None:
        _READBACK_TS.set(value)

    def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        self.last_readback_ts = None
        try:
            if remaining_seconds() <= 0:
                return {"error": {"kind": "deadline_exceeded"}}
            reader = getattr(self.gateway, "read_once", None)
            response = (
                reader(operation, payload, timeout_sec=remaining_seconds())
                if callable(reader)
                else self.gateway.read(operation, payload)
            )
            self.last_readback_ts = (
                datetime.now(UTC).isoformat()
                if isinstance(response, dict) and "error" not in response
                else None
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
        self.last_http_status = None
        statuses: list[int | None] = []
        try:
            with transport.capture_http_status() as statuses:
                writer = getattr(self.gateway, "write_once", None)
                response = (
                    writer(
                        operation,
                        payload,
                        timeout_sec=max(0.1, remaining_seconds() - 1),
                    )
                    if callable(writer)
                    else self.gateway.write(operation, payload)
                )
            return response if isinstance(response, dict) else {"data": response}
        finally:
            self.last_http_status = (
                statuses[0] if statuses and type(statuses[0]) is int else None
            )

    def apply(
        self, operation: str, payload: Mapping[str, object], confirmation_id: str
    ) -> dict[str, object]:
        raw = dict(payload)
        before: dict[str, object] = {}
        key = str(raw.pop("idempotency_key", ""))
        if operation == "deposit_campaign_budget":
            previous = self.ledger.claim(key, raw)
            if previous is not None:
                self.ledger.record(confirmation_id, operation, payload, previous)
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
                self.ledger.record(confirmation_id, operation, payload, result)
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
        if operation in {"start_campaign", "pause_campaign", "stop_campaign"}:
            before = self.read("campaign_counts", {})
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
            response = self.write(operation, raw)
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
            "sent": True,
            "http_status": self.last_http_status,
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
            result["readback_ts"] = self.last_readback_ts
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
        if "readback" in result:
            result["readback_ts"] = result.get("readback_ts") or self.last_readback_ts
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
            readback_ts=datetime.now(UTC).isoformat()
            if counts and "error" not in counts
            else None,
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
