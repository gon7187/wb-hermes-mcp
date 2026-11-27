import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from wb_mcp import server
from wb_mcp.gateway import WBError


class RecordingGateway:
    """In-memory SDK boundary used to observe public MCP behaviour."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.statuses: dict[int, int] = {}
        self.budget = 1000
        self.phrases = ["old"]

    def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        self.calls.append(("read", operation, payload))
        if operation == "campaign_counts":
            return {
                "adverts": [
                    {"status": status, "advert_list": [{"advertId": cid}]}
                    for cid, status in self.statuses.items()
                ]
            }
        if operation == "campaign_budget":
            return {"total": self.budget}
        if operation == "minus_phrases":
            return {
                "items": [{"advert_id": 1, "nm_id": 2, "norm_queries": self.phrases}]
            }
        return {"operation": operation, "payload": payload}

    def write(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        self.calls.append(("write", operation, payload))
        if operation in {"pause_campaign", "start_campaign", "stop_campaign"}:
            cid = payload["campaign_id"]
            assert isinstance(cid, int)
            self.statuses[cid] = {
                "pause_campaign": 11,
                "start_campaign": 9,
                "stop_campaign": 7,
            }[operation]
        if operation == "deposit_campaign_budget":
            amount = payload["amount"]
            assert isinstance(amount, int)
            self.budget += amount
        if operation == "set_minus_phrases":
            phrases = payload["phrases"]
            assert isinstance(phrases, list)
            self.phrases = phrases
        return {"operation": operation, "payload": payload}


class FailingGateway(RecordingGateway):
    def write(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        self.calls.append(("write", operation, payload))
        raise WBError(
            operation=operation,
            kind="request_rejected",
            message="Wildberries rejected this request; review the payload.",
            retryable=False,
        )


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_server_has_wb_name() -> None:
    assert server.create_server(token="test-token").name == "wb_mcp"


def test_main_uses_stdio_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    class RecordingServer:
        transport: str | None = None

        def run(self, *, transport: str) -> None:
            self.transport = transport

    recording_server = RecordingServer()
    monkeypatch.setattr(server, "create_server", lambda: recording_server)

    server.main()

    assert recording_server.transport == "stdio"


@pytest.mark.anyio
async def test_server_exposes_catalog_inventory_order_and_supply_tools() -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    expected = {
        "wb_list_cards",
        "wb_get_card_schema",
        "wb_list_card_errors",
        "wb_list_tags",
        "wb_list_prices",
        "wb_get_stocks",
        "wb_list_warehouses",
        "wb_list_orders",
        "wb_list_new_orders",
        "wb_get_order_statuses",
        "wb_get_order_stickers",
        "wb_list_supplies",
        "wb_get_supply",
        "wb_get_supply_barcode",
        "wb_plan_update_cards",
        "wb_plan_save_media",
        "wb_plan_set_prices",
        "wb_plan_set_stocks",
        "wb_plan_manage_warehouse",
        "wb_plan_cancel_order",
        "wb_plan_create_supply",
        "wb_plan_update_supply",
        "wb_apply_change",
    }

    assert expected <= tools.keys()
    assert tools["wb_list_cards"].annotations is not None
    assert tools["wb_plan_set_prices"].annotations is not None
    assert tools["wb_apply_change"].annotations is not None
    assert tools["wb_list_cards"].annotations.readOnlyHint is True
    assert tools["wb_plan_set_prices"].annotations.readOnlyHint is False
    assert tools["wb_apply_change"].annotations.readOnlyHint is False
    assert tools["wb_apply_change"].annotations.destructiveHint is True
    assert tools["wb_get_order_statuses"].annotations is not None
    assert tools["wb_get_order_statuses"].annotations.readOnlyHint is True
    assert "wb_get_order_details" not in tools
    assert "wb_plan_update_order_status" not in tools
    assert tools["wb_list_orders"].inputSchema["additionalProperties"] is False


@pytest.mark.anyio
async def test_every_tool_has_an_explicit_input_spec() -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        tools = (await client.list_tools()).tools

    assert isinstance(wb_server, server.SafeFastMCP)
    assert {tool.name for tool in tools} == set(wb_server._input_specs)
    for tool in tools:
        assert tool.inputSchema.get("additionalProperties") is False, tool.name


@pytest.mark.anyio
async def test_plan_does_not_call_the_sdk_until_applied_once() -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        empty = await client.call_tool("wb_plan_set_prices", {"payload": {"items": []}})
        assert (
            empty.structuredContent and empty.structuredContent["status"] == "no_change"
        )
        assert (
            "payload" not in empty.structuredContent
            and "confirmation_id" not in empty.structuredContent
        )
        plan = await client.call_tool(
            "wb_plan_set_prices", {"payload": {"items": [{"nmID": 123, "price": 999}]}}
        )

        assert gateway.calls == []
        assert plan.structuredContent is not None
        confirmation_id = plan.structuredContent["confirmation_id"]
        assert isinstance(confirmation_id, str)
        assert plan.structuredContent["summary"] == {
            "operation": "set_prices",
            "payload": {"items_count": 1, "items": [{"nmID": 123, "price": 999}]},
        }

        applied = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )

    assert [c for c in gateway.calls if c[0] == "write"] == [
        ("write", "set_prices", {"items": [{"nmID": 123, "price": 999}]})
    ]
    assert applied.structuredContent is not None
    assert applied.structuredContent["status"] == "applied_unverified"
    assert applied.structuredContent["verified"] is False


@pytest.mark.anyio
async def test_read_tool_routes_its_validated_payload_to_a_named_gateway_operation() -> (
    None
):
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        result = await client.call_tool(
            "wb_list_orders",
            {"payload": {"limit": 10, "next": 0, "date_from": 1_700_000_000}},
        )

    assert gateway.calls == [
        (
            "read",
            "list_orders",
            {"limit": 10, "next": 0, "date_from": 1_700_000_000},
        )
    ]
    assert result.structuredContent == {
        "operation": "list_orders",
        "payload": {"limit": 10, "next": 0, "date_from": 1_700_000_000},
        "server_version": server.SERVER_VERSION,
        "closed_through": server.closed_through(),
        "truncated": False,
    }


@pytest.mark.anyio
async def test_order_statuses_are_read_only_and_use_the_named_read_operation() -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        result = await client.call_tool(
            "wb_get_order_statuses", {"payload": {"order_ids": [12345678]}}
        )

    assert gateway.calls == [("read", "get_order_statuses", {"order_ids": [12345678]})]
    assert result.structuredContent == {
        "operation": "get_order_statuses",
        "payload": {"order_ids": [12345678]},
        "server_version": server.SERVER_VERSION,
        "closed_through": server.closed_through(),
        "truncated": False,
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments",
    [
        {"payload": {"limit": 1, "next": 0}, "secret": "SECRET_MARKER"},
        {"payload": {"limit": 1, "next": 0, "secret": "SECRET_MARKER"}},
        {"payload": {"limit": "SECRET_MARKER", "next": 0}},
    ],
)
async def test_invalid_tool_input_is_a_structured_error_without_echoing_values(
    arguments: dict[str, object],
) -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        result = await client.call_tool("wb_list_orders", arguments)

    assert result.isError is True
    assert result.structuredContent == {
        "ok": False,
        "server_version": server.SERVER_VERSION,
        "closed_through": server.closed_through(),
        "error": {
            "kind": "validation_error",
            "message": "Некорректные параметры инструмента. Проверьте структуру и обязательные поля.",
            "retryable": False,
        },
    }
    assert "SECRET_MARKER" not in json.dumps(result.model_dump(mode="json"))


@pytest.mark.anyio
async def test_failed_apply_consumes_confirmation_and_never_retries_write() -> None:
    gateway = FailingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        plan = await client.call_tool(
            "wb_plan_set_prices", {"payload": {"items": [{"nmID": 123, "price": 999}]}}
        )
        assert plan.structuredContent is not None
        confirmation_id = plan.structuredContent["confirmation_id"]
        assert isinstance(confirmation_id, str)

        failed = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )
        replay = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )

    assert failed.structuredContent is not None
    assert failed.structuredContent["verified"] is False
    assert failed.structuredContent["status"] == "applied_unverified"
    assert replay.structuredContent is not None
    assert replay.structuredContent["replayed_result"] is True
    assert [c for c in gateway.calls if c[0] == "write"] == [
        ("write", "set_prices", {"items": [{"nmID": 123, "price": 999}]})
    ]


@pytest.mark.anyio
async def test_successful_apply_is_single_use_and_never_replays_the_write() -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        plan = await client.call_tool(
            "wb_plan_set_prices", {"payload": {"items": [{"nmID": 123, "price": 999}]}}
        )
        assert plan.structuredContent is not None
        confirmation_id = plan.structuredContent["confirmation_id"]
        assert isinstance(confirmation_id, str)

        applied = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )
        replay = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )

    assert applied.structuredContent is not None
    assert applied.structuredContent["ok"] is True
    assert replay.structuredContent is not None
    assert replay.structuredContent["replayed_result"] is True
    assert [c for c in gateway.calls if c[0] == "write"] == [
        ("write", "set_prices", {"items": [{"nmID": 123, "price": 999}]})
    ]


@pytest.mark.anyio
async def test_plan_summary_redacts_secret_like_values() -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        plan = await client.call_tool(
            "wb_plan_create_supply", {"payload": {"name": "SECRET_MARKER"}}
        )

    assert plan.structuredContent is not None
    assert plan.structuredContent["summary"] == {
        "operation": "create_supply",
        "payload": {"name_length": 13},
    }
    assert "SECRET_MARKER" not in json.dumps(plan.model_dump(mode="json"))


@pytest.mark.anyio
async def test_plan_summary_keeps_business_dates_visible_for_review() -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        plan = await client.call_tool(
            "wb_plan_start_report",
            {
                "payload": {
                    "nm_ids": [987654321],
                    "date_from": "2026-07-01",
                    "date_to": "2026-07-02",
                }
            },
        )

    assert plan.structuredContent is not None
    assert plan.structuredContent["summary"] == {
        "operation": "start_report",
        "payload": {
            "nm_ids": [987654321],
            "date_from": "2026-07-01",
            "date_to": "2026-07-02",
        },
    }


@pytest.mark.anyio
async def test_plan_summary_never_exposes_signed_media_urls() -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())
    signed_url = "https://storage.example.invalid/image.jpg?X-Amz-Signature=abc123"

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        plan = await client.call_tool(
            "wb_plan_save_media",
            {"payload": {"nm_id": 987654321, "media_urls": [signed_url]}},
        )

    assert plan.structuredContent is not None
    assert plan.structuredContent["summary"] == {
        "operation": "save_media",
        "targets": [{"nm_id": 987654321}],
        "payload": {"media_urls_count": 1},
    }
    assert "X-Amz-Signature" not in json.dumps(plan.model_dump(mode="json"))
    assert signed_url not in json.dumps(plan.model_dump(mode="json"))


@pytest.mark.anyio
async def test_server_exposes_every_remaining_business_domain() -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}

    expected = {
        "wb_get_seller_profile",
        "wb_get_tariffs",
        "wb_list_campaigns",
        "wb_get_campaign_counts",
        "wb_get_campaign",
        "wb_get_campaign_stats",
        "wb_get_campaign_bids",
        "wb_get_minimum_campaign_bids",
        "wb_get_campaign_spend_history",
        "wb_get_search_clusters",
        "wb_list_sales",
        "wb_get_sales_funnel",
        "wb_get_search_queries",
        "wb_get_stock_analytics",
        "wb_get_stock_products",
        "wb_get_wb_warehouse_stocks",
        "wb_get_report_status",
        "wb_get_balance",
        "wb_list_financial_documents",
        "wb_list_feedbacks",
        "wb_list_questions",
        "wb_list_chats",
        "wb_list_chat_events",
        "wb_plan_update_campaign",
        "wb_plan_update_bids",
        "wb_plan_update_minus_phrases",
        "wb_plan_start_report",
        "wb_plan_reply_feedback",
        "wb_plan_reply_question",
        "wb_plan_send_chat_message",
        "wb_plan_deposit_campaign_budget",
        "wb_describe_operation",
    }

    assert expected <= names


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "operation"),
    [
        ("wb_get_seller_profile", {}, "seller_profile"),
        ("wb_get_tariffs", {"payload": {"kind": "commission"}}, "tariffs_commission"),
        ("wb_list_campaigns", {}, "list_campaigns"),
        ("wb_get_campaign_counts", {}, "campaign_counts"),
        ("wb_get_campaign", {"payload": {"campaign_id": 1}}, "get_campaign"),
        (
            "wb_get_campaign_stats",
            {
                "payload": {
                    "campaign_ids": [1],
                    "date_from": "2026-07-01",
                    "date_to": "2026-07-02",
                }
            },
            "campaign_stats",
        ),
        (
            "wb_get_campaign_bids",
            {"payload": {"campaign_id": 1, "nm_id": 2}},
            "campaign_bids",
        ),
        (
            "wb_get_minimum_campaign_bids",
            {
                "payload": {
                    "campaign_id": 1,
                    "nm_ids": [2],
                    "payment_type": "cpm",
                    "placement_types": ["search"],
                }
            },
            "minimum_campaign_bids",
        ),
        (
            "wb_get_campaign_spend_history",
            {"payload": {"date_from": "2026-07-01", "date_to": "2026-07-02"}},
            "campaign_spend_history",
        ),
        (
            "wb_get_search_clusters",
            {"payload": {"campaign_id": 1, "nm_id": 2}},
            "search_clusters",
        ),
        (
            "wb_get_sales_funnel",
            {
                "payload": {
                    "date_from": "2026-07-01",
                    "date_to": "2026-07-02",
                    "nm_ids": [2],
                }
            },
            "sales_funnel",
        ),
        (
            "wb_list_sales",
            {"payload": {"date_from": "2026-07-01T00:00:00", "flag": 0}},
            "list_sales",
        ),
        (
            "wb_get_search_queries",
            {
                "payload": {
                    "nm_ids": [2],
                    "date_from": "2026-07-01",
                    "date_to": "2026-07-02",
                }
            },
            "search_queries",
        ),
        (
            "wb_get_stock_analytics",
            {
                "payload": {
                    "nm_ids": [2],
                    "date_from": "2026-07-01",
                    "date_to": "2026-07-02",
                }
            },
            "stock_analytics",
        ),
        (
            "wb_get_stock_products",
            {
                "payload": {
                    "date_from": "2026-07-01",
                    "date_to": "2026-07-02",
                    "stock_type": "",
                    "skip_deleted_nm": True,
                    "order_field": "stockCount",
                    "order_mode": "asc",
                    "availability_filters": [],
                    "limit": 1000,
                    "offset": 0,
                }
            },
            "stock_products",
        ),
        (
            "wb_get_wb_warehouse_stocks",
            {"payload": {"limit": 250000, "offset": 0}},
            "wb_warehouse_stocks",
        ),
        ("wb_get_report_status", {}, "report_status"),
        ("wb_get_balance", {}, "balance"),
        ("wb_list_financial_documents", {}, "financial_documents"),
        (
            "wb_list_feedbacks",
            {"payload": {"is_answered": False, "take": 10, "skip": 0}},
            "feedbacks",
        ),
        (
            "wb_list_questions",
            {"payload": {"is_answered": False, "take": 10, "skip": 0}},
            "questions",
        ),
        ("wb_list_chats", {}, "chats"),
        ("wb_list_chat_events", {}, "chat_events"),
    ],
)
async def test_remaining_read_tools_route_only_to_named_gateway_operations(
    tool_name: str,
    arguments: dict[str, object],
    operation: str,
) -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        result = await client.call_tool(tool_name, arguments)

    assert result.isError is False
    assert len(gateway.calls) == 1
    assert gateway.calls[0][:2] == ("read", operation)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "payload", "operation"),
    [
        (
            "wb_plan_update_campaign",
            {"action": "pause", "campaign_id": 1},
            "pause_campaign",
        ),
        (
            "wb_plan_update_campaign",
            {"action": "delete", "campaign_id": 1},
            "delete_campaign",
        ),
        (
            "wb_plan_update_minus_phrases",
            {
                "campaign_id": 1,
                "nm_id": 2,
                "phrases": ["нецелевой запрос"],
                "mode": "replace",
                "confirm_replace": True,
            },
            "set_minus_phrases",
        ),
        (
            "wb_plan_start_report",
            {
                "nm_ids": [2],
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
            },
            "start_report",
        ),
        (
            "wb_plan_reply_feedback",
            {"feedback_id": "feedback-1", "text": "Спасибо за отзыв"},
            "reply_feedback",
        ),
        (
            "wb_plan_reply_question",
            {"question_id": "question-1", "text": "Да, есть в наличии"},
            "reply_question",
        ),
        (
            "wb_plan_send_chat_message",
            {"reply_sign": "chat-1", "message": "Здравствуйте"},
            "send_chat_message",
        ),
        (
            "wb_plan_deposit_campaign_budget",
            {
                "campaign_id": 1,
                "amount": 3000,
                "source_type": 1,
                "idempotency_key": "legacy-deposit",
            },
            "deposit_campaign_budget",
        ),
    ],
)
async def test_remaining_plan_tools_defer_one_named_write_until_apply(
    tool_name: str,
    payload: dict[str, object],
    operation: str,
) -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        planned = await client.call_tool(tool_name, {"payload": payload})
        assert planned.isError is False
        assert planned.structuredContent is not None
        assert gateway.calls == []
        confirmation_id = planned.structuredContent["confirmation_id"]
        assert isinstance(confirmation_id, str)

        applied = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )

    assert applied.isError is False
    writes = [call for call in gateway.calls if call[0] == "write"]
    assert len(writes) == 1
    assert writes[0][:2] == ("write", operation)


@pytest.mark.anyio
async def test_apply_reports_bids_wildberries_confirmed_but_did_not_store() -> None:
    """WB sometimes answers 200 while keeping the old bid; apply must say so."""

    class StaleBidGateway(RecordingGateway):
        def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
            super().read(operation, payload)
            if operation == "minimum_campaign_bids":
                return {
                    "bids": [
                        {
                            "nm_id": 2,
                            "bids": [
                                {"type": "search", "value": 10000, "currency": "RUB"}
                            ],
                        }
                    ]
                }
            return {
                "adverts": [
                    {
                        "id": 1,
                        "settings": {
                            "payment_type": "cpm",
                            "placements": {"search": True, "recommendations": True},
                        },
                        "nm_settings": [
                            {"nm_id": 2, "bids_kopecks": {"search": 42900}}
                        ],
                    }
                ]
            }

    gateway = StaleBidGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)
    payload = {
        "campaign_id": 1,
        "bids": [{"nm_id": 2, "bid_rub": 515, "placement": "search"}],
    }

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        planned = await client.call_tool("wb_plan_update_bids", {"payload": payload})
        assert planned.structuredContent is not None
        confirmation_id = planned.structuredContent["confirmation_id"]
        applied = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )

    assert applied.structuredContent is not None
    verification = applied.structuredContent["verification"]
    assert verification["applied"] is False
    assert verification["mismatched"][0]["actual_kopecks"] == 42900
    assert verification["mismatched"][0]["expected_kopecks"] == 51500


@pytest.mark.anyio
async def test_plan_update_minus_phrases_allows_an_empty_list_to_clear_them() -> None:
    gateway = RecordingGateway()
    wb_server = server.create_server(token="test-token", gateway=gateway)

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        planned = await client.call_tool(
            "wb_plan_update_minus_phrases",
            {
                "payload": {
                    "campaign_id": 1,
                    "nm_id": 2,
                    "phrases": [],
                    "mode": "replace",
                    "confirm_replace": True,
                }
            },
        )

        assert planned.isError is False
        assert gateway.calls == []
        assert planned.structuredContent is not None
        confirmation_id = planned.structuredContent["confirmation_id"]
        assert isinstance(confirmation_id, str)

        applied = await client.call_tool(
            "wb_apply_change", {"confirmation_id": confirmation_id}
        )

    assert applied.isError is False
    assert [c for c in gateway.calls if c[0] == "write"] == [
        (
            "write",
            "set_minus_phrases",
            {"campaign_id": 1, "nm_id": 2, "phrases": []},
        )
    ]


@pytest.mark.anyio
async def test_describe_operation_exposes_public_help_without_sdk_internals() -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        result = await client.call_tool(
            "wb_describe_operation", {"tool_name": "wb_get_campaign_stats"}
        )

    assert result.isError is False
    assert result.structuredContent is not None
    assert result.structuredContent["tool"] == "wb_get_campaign_stats"
    rendered = json.dumps(result.structuredContent, ensure_ascii=False)
    assert "adv_" not in rendered
    assert "api_" not in rendered


@pytest.mark.anyio
async def test_describe_operation_covers_catalog_and_confirmation_tools() -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        catalog = await client.call_tool(
            "wb_describe_operation", {"tool_name": "wb_list_cards"}
        )
        confirmation = await client.call_tool(
            "wb_describe_operation", {"tool_name": "wb_plan_set_prices"}
        )

    assert catalog.structuredContent is not None
    assert catalog.structuredContent["ok"] is True
    assert catalog.structuredContent["tool"] == "wb_list_cards"
    assert confirmation.structuredContent is not None
    assert confirmation.structuredContent["plan_then_apply"] is True


@pytest.mark.anyio
async def test_every_exposed_tool_has_public_glm_help() -> None:
    wb_server = server.create_server(token="test-token", gateway=RecordingGateway())

    async with create_connected_server_and_client_session(
        wb_server, raise_exceptions=True
    ) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}

    assert names == set(server._PUBLIC_OPERATION_HELP)


def test_campaign_stats_daily_view_drops_only_the_platform_breakdown() -> None:
    """days[].apps is over 90% of the payload and is never read by callers."""

    raw: dict[str, object] = {
        "data": [
            {
                "advertId": 1,
                "sum": 10.0,
                "orders": 2,
                "boosterStats": [{"date": "2026-09-21", "position": 3}],
                "days": [
                    {
                        "date": "2026-09-21",
                        "sum": 10.0,
                        "orders": 2,
                        "apps": [{"appType": 32, "views": 5}],
                    }
                ],
            }
        ]
    }

    trimmed = server._campaign_stats_view(raw, "daily")

    assert isinstance(trimmed["data"], list)
    day = trimmed["data"][0]["days"][0]
    assert day == {"date": "2026-09-21", "sum": 10.0, "orders": 2}
    assert "boosterStats" not in trimmed["data"][0]
    assert trimmed["data"][0]["sum"] == 10.0


def test_campaign_stats_summary_view_keeps_campaign_totals_without_days() -> None:
    raw: dict[str, object] = {
        "data": [{"advertId": 1, "sum": 10.0, "days": [{"date": "2026-09-21"}]}]
    }

    trimmed = server._campaign_stats_view(raw, "summary")

    assert trimmed["data"] == [{"advertId": 1, "sum": 10.0}]


def test_campaign_stats_full_view_is_returned_untouched() -> None:
    raw: dict[str, object] = {
        "data": [{"advertId": 1, "days": [{"date": "x", "apps": [{"appType": 1}]}]}]
    }

    assert server._campaign_stats_view(raw, "full") is raw


def test_campaign_counts_summary_keeps_the_campaign_ids() -> None:
    """The IDs are the reason to call this tool, only changeTime is dropped."""

    raw: dict[str, object] = {
        "all": 2,
        "adverts": [
            {
                "type": 9,
                "status": 9,
                "count": 2,
                "advert_list": [
                    {"advertId": 11, "changeTime": "2026-09-21T10:00:00+03:00"},
                    {"advertId": 22, "changeTime": "2026-09-22T10:00:00+03:00"},
                ],
            }
        ],
    }

    trimmed = server._campaign_counts_view(raw, "summary")

    assert isinstance(trimmed["adverts"], list)
    assert trimmed["adverts"][0]["campaign_ids"] == [11, 22]
    assert trimmed["all"] == 2


def test_stock_products_summary_keeps_trade_metrics_and_drops_photos() -> None:
    raw: dict[str, object] = {
        "data": {
            "currency": "RUB",
            "items": [
                {
                    "nmID": 7,
                    "name": "Шкаф",
                    "vendorCode": "П001",
                    "subjectName": "Шкафы",
                    "mainPhoto": "https://example.invalid/1.webp",
                    "metrics": {
                        "ordersCount": 3,
                        "ordersSum": 300,
                        "stockCount": 10,
                        "avgOrdersByMonth": [{"value": 1}],
                        "currentPrice": {"minPrice": 100, "maxPrice": 100},
                    },
                }
            ],
        }
    }

    trimmed = server._stock_products_view(raw, "summary")

    assert isinstance(trimmed["data"], dict)
    item = trimmed["data"]["items"][0]
    assert "mainPhoto" not in item
    assert "avgOrdersByMonth" not in item["metrics"]
    assert item["metrics"]["ordersSum"] == 300
    assert item["metrics"]["minPrice"] == 100


@pytest.mark.anyio
async def test_seller_profile_preserves_seller_work_and_rejects_old_ad_confirmations(
    monkeypatch,
):
    from wb_mcp.changes import ChangeStore
    from wb_mcp.writes import WriteLedger

    gateway = RecordingGateway()
    store = ChangeStore()
    full = server.create_server(token="test-token", gateway=gateway, change_store=store)
    full_names = {t.name for t in await full.list_tools()}
    ad = store.create("deposit_campaign_budget", {"campaign_id": 1, "amount": 5000})
    saved_ad = store.create("pause_campaign", {"campaign_id": 1})
    store.consume(saved_ad.confirmation_id)
    ledger = WriteLedger()
    ledger.record(
        saved_ad.confirmation_id,
        saved_ad.operation,
        saved_ad.payload,
        {"status": "pending"},
    )
    monkeypatch.setenv("WB_MCP_SCOPE", "seller")
    scoped = server.create_server(
        token="test-token", gateway=gateway, change_store=store
    )
    allowed = {t.name for t in await scoped.list_tools()}
    expected_ads = {
        "wb_list_campaigns",
        "wb_get_campaign_counts",
        "wb_get_campaign",
        "wb_get_campaign_stats",
        "wb_get_campaign_spend_history",
        "wb_get_campaign_bids",
        "wb_get_minimum_campaign_bids",
        "wb_get_campaign_budget",
        "wb_get_search_cluster_stats",
        "wb_get_search_clusters",
        "wb_get_minus_phrases",
        "wb_get_cluster_bids",
        "wb_get_adv_balance",
        "wb_get_budget_deposits",
        "wb_plan_update_campaign",
        "wb_plan_update_bids",
        "wb_plan_update_minus_phrases",
        "wb_audit_campaigns",
        "wb_plan_update_placements",
        "wb_plan_update_cluster_bids",
        "wb_plan_reset_cluster_bids",
        "wb_plan_deposit_campaign_budget",
        "wb_portfolio_overview",
        "wb_campaign_diagnose",
        "wb_get_campaigns_budgets",
        "wb_spend_forecast",
    }
    assert full_names - allowed == expected_ads and allowed <= full_names
    async with create_connected_server_and_client_session(
        scoped, raise_exceptions=True
    ) as client:
        read = await client.call_tool("wb_get_balance", {})
        assert read.structuredContent and not read.isError
        proposal = await client.call_tool(
            "wb_plan_set_prices", {"payload": {"items": [{"nmID": 1, "price": 2000}]}}
        )
        assert proposal.structuredContent
        price_id = proposal.structuredContent["confirmation_id"]
        gateway.calls.clear()
        attempted = await client.call_tool("wb_get_campaign_stats", {})
        assert (
            attempted.isError or (attempted.structuredContent or {}).get("ok") is False
        )
        for ad_id in (ad.confirmation_id, saved_ad.confirmation_id):
            for name, args in (
                ("wb_apply_change", {"confirmation_id": ad_id}),
                ("wb_apply_changes", {"confirmation_ids": [price_id, ad_id]}),
            ):
                response = await client.call_tool(name, args)
                assert (
                    response.structuredContent
                    and response.structuredContent["ok"] is False
                )
        assert not gateway.calls
        run = await client.call_tool(
            "wb_apply_changes", {"confirmation_ids": [price_id], "scope": "seller"}
        )
        assert run.structuredContent
        assert [op for kind, op, _ in gateway.calls if kind == "write"] == [
            "set_prices"
        ]
    async with create_connected_server_and_client_session(
        full, raise_exceptions=True
    ) as client:
        gateway.calls.clear()
        wrong_profile = await client.call_tool(
            "wb_apply_change",
            {"confirmation_id": ad.confirmation_id, "scope": "seller"},
        )
        assert (
            wrong_profile.isError
            or (wrong_profile.structuredContent or {}).get("ok") is False
        )
        assert not gateway.calls
