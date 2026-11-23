"""Journal facts, migration, retention and non-reversible money operations."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from wb_mcp.writes import WriteExecutor, WriteLedger


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_legacy_start_and_timezone_filter(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE journal (ts TEXT, confirmation_id TEXT, operation TEXT, payload TEXT, result TEXT)"
        )
        db.execute(
            "INSERT INTO journal VALUES (?,?,?,?,?)",
            (
                "2026-11-22T22:30:00+00:00",
                "old",
                "update_placements",
                json.dumps(
                    {
                        "campaigns": [
                            {
                                "campaign_id": 42,
                                "search": False,
                                "recommendations": True,
                            }
                        ]
                    }
                ),
                json.dumps(
                    {
                        "verified": True,
                        "before": {
                            "adverts": [
                                {
                                    "id": 42,
                                    "settings": {
                                        "placements": {
                                            "search": True,
                                            "recommendations": True,
                                        }
                                    },
                                }
                            ]
                        },
                        "readback": {
                            "campaign_id": 42,
                            "search": False,
                            "recommendations": True,
                        },
                    }
                ),
            ),
        )
    ledger = WriteLedger(path)
    result = ledger.query_journal(
        "2026-11-23", "2026-11-23", campaign_id=42, timezone="Europe/Moscow"
    )
    assert result["journal_started_at"] == "2026-11-22T22:30:00+00:00"
    assert len(result["changes"]) == 1
    assert result["changes"][0]["http_status"] is None
    assert result["note"]
    assert (
        ledger.query_journal("2026-11-23", "2026-11-23", timezone="UTC")["changes"]
        == []
    )
    rollback = ledger.query_journal("2026-11-23", "2026-11-23", format="rollback")[
        "changes"
    ][0]
    assert rollback["restore"] == {"search": True}


def test_deposit_journal_and_dedup_do_not_invent_inverse(tmp_path):
    class Gateway:
        total = 1000
        writes = 0

        def read(self, operation, payload):
            return {"total": self.total}

        def write(self, operation, payload):
            self.writes += 1
            self.total += payload["amount"]
            return {}

    gateway = Gateway()
    ledger = WriteLedger(tmp_path / "state.db")
    executor = WriteExecutor(gateway, ledger)
    payload = {"campaign_id": 42, "amount": 1000, "idempotency_key": "single"}
    executor.apply("deposit_campaign_budget", payload, "first")
    executor.apply("deposit_campaign_budget", payload, "second")
    day = datetime.now(UTC).date().isoformat()
    result = ledger.query_journal(
        day, day, operation="deposit_campaign_budget", timezone="UTC"
    )
    assert len(result["changes"]) == 2
    mutation = next(r for r in result["changes"] if r["confirmation_id"] == "first")
    assert mutation["before"]["budget"] == 1000
    assert mutation["after"]["budget"] == 2000
    assert mutation["verified"] is True
    assert mutation["readback_ts"]
    assert (
        mutation["http_status"] is None
    )  # Fake gateway supplies no transport evidence.
    assert mutation["idempotency_key"] == "single"
    rollback = ledger.query_journal(day, day, format="rollback", timezone="UTC")[
        "changes"
    ]
    assert len(rollback) == 1
    assert all(r["automatic"] is False and "restore" not in r for r in rollback)
    assert all("manual" in r["action"] for r in rollback)
    assert gateway.writes == 1


def test_retention_keeps_deposit_and_confirmation_receipts(tmp_path):
    ledger = WriteLedger(tmp_path / "state.db")
    ledger.claim("forever", {"amount": 1000})
    ledger.finish("forever", {"verified": True, "status": "applied_verified"})
    old = (datetime.now(UTC) - timedelta(days=181)).isoformat()
    ledger.record(
        "old", "deposit_campaign_budget", {"campaign_id": 42}, {"verified": True}
    )
    with ledger.connect() as db:
        db.execute("UPDATE journal SET ts=?", (old,))
        db.execute("UPDATE write_receipts SET ts=?", (old,))
        db.execute("UPDATE deposit_retention SET retention_since=?", (old,))
    old_file = tmp_path / f"changes-journal-{old[:10]}.jsonl"
    old_file.write_text("{}\n")
    ledger.cleanup()
    assert not old_file.exists()
    receipt = ledger.lookup("old")
    assert receipt is not None and receipt[1] == {}
    assert receipt[2]["history_expired"] is True
    assert "before" not in receipt[2]
    duplicate = ledger.claim("forever", {"amount": 1000})
    assert duplicate is not None and duplicate["status"] == "already_applied"
    assert ledger.query_journal("2020-01-01", "2030-01-01")["changes"] == []


def test_migration_preserves_v2_insert_and_recent_undated_money_proof(tmp_path):
    path = tmp_path / "state.db"
    proof = {
        "verified": True,
        "status": "applied_verified",
        "before": {"total": 1000},
        "readback": {"total": 2000},
    }
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE deposits (key TEXT PRIMARY KEY, payload TEXT NOT NULL, result TEXT)"
        )
        db.execute(
            "INSERT INTO deposits VALUES (?, ?, ?)",
            ("legacy", json.dumps({"amount": 1000}, sort_keys=True), json.dumps(proof)),
        )
    ledger = WriteLedger(path)
    with ledger.connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO deposits VALUES (?, ?, NULL)",
            ("v2-still-works", "{}"),
        )
    duplicate = ledger.claim("legacy", {"amount": 1000})
    assert duplicate is not None and duplicate["previous_result"] == proof
    assert duplicate["status"] == "already_applied"


@pytest.mark.anyio
async def test_public_apply_journals_minus_batch_replay_and_http(tmp_path, monkeypatch):
    import time

    from wb_mcp import writes
    from wb_mcp.server import create_server

    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("WB_MCP_TOOLSET", "full")
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path / "requests"))
    monkeypatch.setattr("wb_mcp.server.time.sleep", lambda _: None)

    class Gateway:
        def __init__(self):
            self.total = 1000
            self.phrases = ["old"]
            self.writes = 0

        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            writes.transport._record(
                "https://example.invalid/read", "GET", 200, {}, time.monotonic()
            )
            if operation == "campaign_budget":
                return {"total": self.total}
            return {
                "items": [{"advert_id": 42, "nm_id": 2, "norm_queries": self.phrases}]
            }

        def write(
            self, operation: str, payload: dict[str, object]
        ) -> dict[str, object]:
            self.writes += 1
            writes.transport._record(
                "https://example.invalid/write", "POST", 201, {}, time.monotonic()
            )
            if operation == "deposit_campaign_budget":
                amount = payload["amount"]
                assert isinstance(amount, int)
                self.total += amount
            else:
                phrases = payload["phrases"]
                assert isinstance(phrases, list)
                self.phrases = phrases
            return {}

    async def call(server, name, arguments):
        result = await server.call_tool(name, arguments)
        if isinstance(result, tuple):
            return result[1]
        return json.loads(result.content[0].text)

    gateway = Gateway()
    server = create_server(gateway=gateway)
    money = {"campaign_id": 42, "amount": 1000, "idempotency_key": "only-once"}
    first = await call(server, "wb_plan_deposit_campaign_budget", {"payload": money})
    second = await call(
        server,
        "wb_plan_update_minus_phrases",
        {"payload": {"campaign_id": 42, "nm_id": 2, "phrases": ["new"]}},
    )
    batch = await call(
        server,
        "wb_apply_changes",
        {"confirmation_ids": [first["confirmation_id"], second["confirmation_id"]]},
    )
    assert batch["applied"] == 2
    await call(server, "wb_apply_change", {"confirmation_id": first["confirmation_id"]})
    duplicate = await call(
        server, "wb_plan_deposit_campaign_budget", {"payload": money}
    )
    await call(
        server, "wb_apply_change", {"confirmation_id": duplicate["confirmation_id"]}
    )
    day = datetime.now(UTC).date().isoformat()
    journal = await call(
        server,
        "wb_changes_journal",
        {
            "payload": {
                "date_from": day,
                "date_to": day,
                "timezone": "UTC",
                "campaign_id": 42,
                "verified": True,
                "limit": 2,
            }
        },
    )
    assert journal["total_rows"] == 3 and journal["has_more"] is True
    assert all(
        r["http_status"] == 201
        for r in journal["changes"]
        if r["event_type"] != "deduplicated"
    )
    assert any(r["replay_count"] == 1 for r in journal["changes"])
    page = await call(
        server,
        "wb_changes_journal",
        {
            "payload": {
                "date_from": day,
                "date_to": day,
                "timezone": "UTC",
                "operation": "merge_minus_phrases",
            }
        },
    )
    assert page["changes"][0]["before"] == {"phrases": ["old"]}
    assert page["changes"][0]["after"]["phrases"] == ["new", "old"]
    assert gateway.writes == 2
    assert list(tmp_path.glob("changes-journal-*.jsonl"))


def test_shared_executor_evidence_is_context_local(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from wb_mcp import writes

    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path / "requests"))
    barrier = Barrier(2)

    class Gateway:
        def write(self, operation, payload):
            writes.transport._record(
                "https://example.invalid/test",
                "POST",
                payload["status"],
                {},
                time.monotonic(),
            )
            barrier.wait()
            return {}

    executor = WriteExecutor(Gateway(), WriteLedger(tmp_path / "state.db"))

    def worker(status):
        executor.write("fake", {"status": status})
        executor.last_readback_ts = str(status)
        barrier.wait()
        return executor.last_http_status, executor.last_readback_ts

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, [201, 204]))
    assert results == [(201, "201"), (204, "204")]


def test_rollback_scopes_batch_and_uses_actual_changed_bid_fields(tmp_path):
    ledger = WriteLedger(tmp_path / "state.db")
    before = {
        "adverts": [
            {
                "id": i,
                "settings": {"placements": {"search": True, "recommendations": True}},
                "nm_settings": [
                    {
                        "nm_id": 2,
                        "bids_kopecks": {"search": 15000, "recommendations": 5000},
                    }
                ],
            }
            for i in [1, 2]
        ]
    }
    ledger.record(
        "zones",
        "update_placements",
        {"campaigns": [{"campaign_id": 1}, {"campaign_id": 2}]},
        {
            "sent": True,
            "verified": True,
            "before": before,
            "readback": [
                {"campaign_id": 1, "search": False, "recommendations": True},
                {"campaign_id": 2, "search": True, "recommendations": False},
            ],
        },
    )
    after = {
        "adverts": [
            {
                "id": 1,
                "nm_settings": [
                    {
                        "nm_id": 2,
                        "bids_kopecks": {"search": 20000, "recommendations": 7000},
                    }
                ],
            }
        ]
    }
    ledger.record(
        "bids",
        "update_bids",
        {
            "campaign_id": 1,
            "bids": [{"nm_id": 2, "placement": "search", "bid_kopecks": 99999}],
        },
        {"sent": True, "verified": True, "before": before, "readback": after},
    )
    day = datetime.now(UTC).date().isoformat()
    scoped = ledger.query_journal(
        day, day, campaign_id=2, timezone="UTC", format="rollback"
    )["changes"]
    assert len(scoped) == 1 and scoped[0]["campaign_id"] == 2
    assert scoped[0]["restore"] == {"recommendations": True}
    bids = ledger.query_journal(
        day, day, operation="update_bids", timezone="UTC", format="rollback"
    )["changes"][0]
    assert bids["restore"] == {
        "bids": [{"nm_id": 2, "placement": "search", "bid_rub": 150.0}]
    }


def test_rollback_status_and_minus_and_unverified_blocker(tmp_path):
    ledger = WriteLedger(tmp_path / "state.db")
    count = lambda status: {
        "adverts": [{"status": status, "advert_list": [{"advertId": 42}]}]
    }
    ledger.record(
        "start",
        "start_campaign",
        {"campaign_id": 42},
        {"sent": True, "verified": True, "before": count(11), "readback": count(9)},
    )
    ledger.record(
        "minus",
        "merge_minus_phrases",
        {"campaign_id": 42, "nm_id": 2},
        {
            "sent": True,
            "verified": True,
            "before": {"phrases": ["old"]},
            "readback": {"phrases": ["old", "new"]},
        },
    )
    ledger.record(
        "unknown",
        "start_campaign",
        {"campaign_id": 42},
        {
            "sent": True,
            "verified": False,
            "before": count(11),
            "readback": {"error": {"kind": "timeout"}},
        },
    )
    day = datetime.now(UTC).date().isoformat()
    result = ledger.query_journal(day, day, timezone="UTC", format="rollback")[
        "changes"
    ]
    by_id = {r["confirmation_id"]: r for r in result}
    assert by_id["start"]["restore"] == {"action": "pause"}
    assert by_id["minus"]["restore"]["phrases"] == ["old"]
    assert (
        by_id["unknown"]["action"] == "manual_review"
        and "restore" not in by_id["unknown"]
    )
