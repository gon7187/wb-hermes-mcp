"""Money/status evidence uses fake WB responses and never the real API."""

import json
from datetime import UTC

import pytest

from wb_mcp.gateway import WBError
from wb_mcp.server import create_server
from wb_mcp.writes import WriteExecutor, WriteLedger, minus_pairs


class MoneyGateway:
    def __init__(self):
        self.total = 2000
        self.writes = 0

    def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        return {"total": self.total}

    def write(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        self.writes += 1
        amount = payload["amount"]
        assert isinstance(amount, int)
        self.total += amount
        raise WBError(
            operation=operation,
            kind="sdk_error",
            message="ambiguous response",
            retryable=False,
        )


def test_deposit_readback_survives_sdk_error_and_restart(tmp_path):
    gateway = MoneyGateway()
    payload = {
        "campaign_id": 42,
        "amount": 1000,
        "source_type": 1,
        "idempotency_key": "single",
    }
    executor = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db"))
    result = executor.apply("deposit_campaign_budget", payload, "plan1")
    assert result["status"] == "applied_verified"
    assert result["verified"] is True
    assert result["verification"] == {
        "before": 2000,
        "after": 3000,
        "delta": 1000,
        "delta_expected": 1000,
    }
    restarted = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db"))
    assert (
        restarted.apply("deposit_campaign_budget", payload, "plan2")["status"]
        == "already_applied"
    )
    assert gateway.writes == 1
    assert gateway.total == 3000
    assert (
        restarted.apply(
            "deposit_campaign_budget", {**payload, "amount": 2000}, "plan3"
        )["status"]
        == "idempotency_conflict"
    )


def test_crash_claim_never_replays_deposit(tmp_path):
    ledger = WriteLedger(tmp_path / "ledger.db")
    payload = {"campaign_id": 42, "amount": 1000, "source_type": 1}
    assert ledger.claim("crashed", payload) is None
    gateway = MoneyGateway()
    result = WriteExecutor(gateway, ledger).apply(
        "deposit_campaign_budget", {**payload, "idempotency_key": "crashed"}, "plan"
    )
    assert result["status"] == "pending"
    assert result["pending"] is True
    assert gateway.writes == 0


def test_minus_pair_is_not_confused_with_other_product():
    result = minus_pairs(
        {"items": [{"advert_id": 42, "nm_id": 2, "norm_queries": ["x"]}]},
        [{"campaign_id": 42, "nm_id": 1}, {"campaign_id": 42, "nm_id": 2}],
    )
    assert result["pairs"] == [{"campaign_id": 42, "nm_id": 2, "phrases": ["x"]}]
    assert result["missing_pairs"] == [{"campaign_id": 42, "nm_id": 1}]
    assert result["fetched_at"]


def test_start_polling_is_honest_and_no_retry(tmp_path, monkeypatch):
    class Gateway:
        def __init__(self):
            self.writes = 0
            self.reads = 0

        def write(
            self, operation: str, payload: dict[str, object]
        ) -> dict[str, object]:
            self.writes += 1
            return {}

        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            self.reads += 1
            return {
                "adverts": [
                    {
                        "status": 9 if self.reads == 3 else 11,
                        "advert_list": [{"advertId": 42}],
                    }
                ]
            }

    clock = [0.0]
    monkeypatch.setattr("wb_mcp.writes.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "wb_mcp.writes.time.sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )
    gateway = Gateway()
    result = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db")).apply(
        "start_campaign", {"campaign_id": 42}, "plan"
    )
    assert result["observed_status"] == 9
    assert result["verified"] is True
    assert result["waited_sec"] == 10
    assert gateway.writes == 1


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def call(server, name, arguments):
    result = await server.call_tool(name, arguments)
    if isinstance(result, tuple):
        return result[1]
    if hasattr(result, "content"):
        return json.loads(result.content[0].text)
    return json.loads(result[0].text)


@pytest.mark.anyio
async def test_placements_plan_apply_readback_and_dry_run(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "ledger.db"))

    class Gateway:
        def __init__(self):
            self.search = True
            self.writes = 0

        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            return {
                "adverts": [
                    {
                        "id": 42,
                        "settings": {
                            "placements": {
                                "search": self.search,
                                "recommendations": True,
                            }
                        },
                    }
                ]
            }

        def write(
            self, operation: str, payload: dict[str, object]
        ) -> dict[str, object]:
            self.writes += 1
            campaigns = payload["campaigns"]
            assert isinstance(campaigns, list)
            self.search = campaigns[0]["search"]
            return {}

    gateway = Gateway()
    server = create_server(gateway=gateway)
    payload = {
        "campaigns": [{"campaign_id": 42, "search": False, "recommendations": True}]
    }
    dry = await call(
        server, "wb_plan_update_placements", {"payload": {**payload, "dry_run": True}}
    )
    assert dry["status"] == "dry_run" and "confirmation_id" not in dry
    assert dry["summary"]["payload"] == dry["payload"] == payload
    plan = await call(server, "wb_plan_update_placements", {"payload": payload})
    assert plan["summary"]["payload"] == plan["payload"] == payload
    assert plan["summary"]["targets"][0]["search"] == {"before": True, "after": False}
    assert plan["expires_at"]
    result = await call(
        server, "wb_apply_change", {"confirmation_id": plan["confirmation_id"]}
    )
    assert result["verified"] is True
    assert result["readback"]["search"] is False
    repeated = await call(server, "wb_plan_update_placements", {"payload": payload})
    assert repeated["status"] == "no_change"
    assert "payload" not in repeated and "payload" not in repeated["summary"]
    assert gateway.writes == 1


@pytest.mark.anyio
async def test_minus_replace_requires_explicit_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "ledger.db"))
    server = create_server(gateway=MoneyGateway())
    result = await call(
        server,
        "wb_plan_update_minus_phrases",
        {"payload": {"campaign_id": 42, "nm_id": 1, "phrases": [], "mode": "replace"}},
    )
    assert result["ok"] is False


@pytest.mark.parametrize(
    ("operation", "payload", "observed"),
    [
        (
            "set_stocks",
            {"warehouse_id": 7, "stocks": [{"chrtId": 2, "amount": 0}]},
            {"stocks": [{"chrtId": 2, "amount": 0}]},
        ),
        (
            "set_prices",
            {"items": [{"nmID": 2, "price": 999, "discount": 10}]},
            {
                "data": {
                    "listGoods": [
                        {"nmID": 2, "discount": 10, "sizes": [{"price": 999}]}
                    ]
                }
            },
        ),
        (
            "update_cards",
            {"cards": [{"nmID": 2, "title": "Changed"}]},
            {"cards": [{"nmID": 2, "title": "Changed", "extra": True}]},
        ),
    ],
)
def test_generic_write_uses_matching_readback(tmp_path, operation, payload, observed):
    class Gateway:
        def __init__(self):
            self.saved = False
            self.reads = []

        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            self.reads.append(operation)
            return observed if self.saved else {}

        def write(
            self, operation: str, payload: dict[str, object]
        ) -> dict[str, object]:
            self.saved = True
            return {}

    gateway = Gateway()
    result = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db")).apply(
        operation, payload, "plan"
    )
    assert result["verified"] is True
    assert result["status"] == "applied_verified"
    assert len(gateway.reads) == 2


def test_status_pending_has_read_only_repeat(tmp_path, monkeypatch):
    class Gateway:
        def __init__(self):
            self.writes = 0

        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            return {"adverts": [{"status": 11, "advert_list": [{"advertId": 42}]}]}

        def write(
            self, operation: str, payload: dict[str, object]
        ) -> dict[str, object]:
            self.writes += 1
            return {}

    clock = [0.0]
    monkeypatch.setattr("wb_mcp.writes.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "wb_mcp.writes.time.sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )
    gateway = Gateway()
    executor = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db"))
    result = executor.apply("start_campaign", {"campaign_id": 42}, "plan")
    assert result["status"] == "pending"
    assert result["verified"] is False
    assert result["pending_id"] == "plan"
    executor.wait_status("start_campaign", {"campaign_id": 42}, "plan")
    assert gateway.writes == 1


@pytest.mark.anyio
async def test_expired_plan_exposes_recreate_hint(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from wb_mcp.changes import ChangeStore

    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "ledger.db"))
    now = [datetime(2026, 11, 23, tzinfo=UTC)]
    store = ChangeStore(ttl=timedelta(seconds=1), clock=lambda: now[0])
    server = create_server(gateway=MoneyGateway(), change_store=store)
    plan = await call(
        server,
        "wb_plan_set_prices",
        {"payload": {"items": [{"nmID": 123, "price": 999}]}},
    )
    now[0] += timedelta(seconds=1)
    result = await call(
        server, "wb_apply_change", {"confirmation_id": plan["confirmation_id"]}
    )
    assert result["expired"] is True
    assert result["hint"] == "создай заново"


def test_unknown_budget_prevents_any_deposit(tmp_path):
    class Gateway(MoneyGateway):
        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            return {}

    gateway = Gateway()
    result = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db")).apply(
        "deposit_campaign_budget",
        {
            "campaign_id": 42,
            "amount": 1000,
            "source_type": 1,
            "idempotency_key": "missing-before",
        },
        "plan",
    )
    assert result["status"] == "failed_not_applied"
    assert result["verified"] is False
    assert gateway.writes == 0


def test_failed_deposit_key_never_claims_already_applied(tmp_path):
    class Gateway(MoneyGateway):
        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            return {}

    gateway = Gateway()
    executor = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db"))
    payload = {"campaign_id": 42, "amount": 1000, "idempotency_key": "failed"}
    assert (
        executor.apply("deposit_campaign_budget", payload, "one")["status"]
        == "failed_not_applied"
    )
    result = executor.apply("deposit_campaign_budget", payload, "two")
    assert result["status"] == "failed_not_applied"
    assert result["verified"] is False and gateway.writes == 0


@pytest.mark.anyio
async def test_dry_run_cannot_echo_token_and_journal_redacts(tmp_path, monkeypatch):
    token = "wb-secret-token-marker"
    monkeypatch.setenv("WB_API_TOKEN", token)
    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "ledger.db"))
    server = create_server(gateway=MoneyGateway())
    result = await call(
        server, "wb_plan_create_supply", {"payload": {"name": token, "dry_run": True}}
    )
    assert result["ok"] is False
    assert token not in json.dumps(result)
    ledger = WriteLedger(tmp_path / "other.db")
    ledger.record("one", "example", {"name": token}, {"token": token})
    assert token not in str(ledger.lookup("one"))


@pytest.mark.anyio
async def test_batch_deadline_preserves_unsent_and_restart_never_resends(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WB_MCP_STATE_DB", str(tmp_path / "ledger.db"))
    clock = [0.0]
    monkeypatch.setattr("wb_mcp.writes.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "wb_mcp.writes.time.sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )

    class Gateway:
        def __init__(self):
            self.writes = []
            self.running = False

        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            return {
                "adverts": [
                    {
                        "status": 9 if self.running else 11,
                        "advert_list": [{"advertId": i} for i in range(1, 10)],
                    }
                ]
            }

        def read_once(self, operation, payload, timeout_sec):
            clock[0] += min(1, timeout_sec)
            return self.read(operation, payload)

        def write(
            self, operation: str, payload: dict[str, object]
        ) -> dict[str, object]:
            self.writes.append(payload["campaign_id"])
            return {}

        def write_once(self, operation, payload, timeout_sec):
            clock[0] += min(1, timeout_sec)
            return self.write(operation, payload)

    gateway = Gateway()
    server = create_server(gateway=gateway)
    confirmations = []
    for campaign_id in range(1, 10):
        plan = await call(
            server,
            "wb_plan_update_campaign",
            {"payload": {"action": "start", "campaign_id": campaign_id}},
        )
        confirmations.append(plan["confirmation_id"])
    result = await call(server, "wb_apply_changes", {"confirmation_ids": confirmations})
    assert clock[0] <= 50
    assert len(gateway.writes) < 9
    assert any(row["status"] == "not_attempted" for row in result["results"])
    assert all(row["confirmation_id"] for row in result["results"])
    sent = len(gateway.writes)
    gateway.running = True
    restarted = create_server(gateway=gateway)
    prior = await call(
        restarted, "wb_apply_change", {"confirmation_id": confirmations[0]}
    )
    assert prior["verified"] is True
    assert len(gateway.writes) == sent
    # An unsent plan is still usable in the original server.
    unsent = next(
        row["confirmation_id"]
        for row in result["results"]
        if row["status"] == "not_attempted"
    )
    resumed = await call(server, "wb_apply_change", {"confirmation_id": unsent})
    assert resumed["verified"] is True
    assert len(gateway.writes) == sent + 1


def test_unacknowledged_deposit_can_still_settle_after_first_read(tmp_path):
    class Delayed(MoneyGateway):
        def write(self, operation, payload):
            self.writes += 1
            raise WBError(
                operation=operation,
                kind="response_unverified",
                message="no receipt",
                retryable=False,
            )

    gateway = Delayed()
    executor = WriteExecutor(gateway, WriteLedger(tmp_path / "ledger.db"))
    payload = {
        "campaign_id": 1,
        "amount": 1000,
        "source_type": 1,
        "idempotency_key": "delayed",
    }
    result = executor.apply("deposit_campaign_budget", payload, "first")
    assert result["status"] == "applied_unverified"
    assert (
        executor.apply("deposit_campaign_budget", payload, "repeat")["verified"]
        is False
    )
    assert gateway.writes == 1
