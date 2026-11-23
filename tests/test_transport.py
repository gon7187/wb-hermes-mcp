"""Offline transport evidence: real SDK hook, shared pacing, redaction and safe retries."""

import json
from datetime import datetime
from types import SimpleNamespace
from typing import ClassVar

import pytest

from wb_mcp import transport
from wb_mcp.gateway import WBError, WildberriesGateway


def test_shared_throttle_reserves_one_schedule_across_callers() -> None:
    now = [100.0]
    limiter = transport.Throttle(clock=lambda: now[0])
    waits: list[float] = []

    def sleeping(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    limiter.wait("clusters", 6, sleeping)
    limiter.wait("clusters", 6, sleeping)
    limiter.wait("clusters", 6, sleeping)
    assert waits == [6.0, 6.0]


def test_sdk_doc_rates_and_cluster_floor() -> None:
    from wildberries_sdk import items, promotion

    assert (
        transport.interval_for(
            "campaign_bids", promotion.DefaultApi.api_advert_v0_bids_recommendations_get
        )
        == 12
    )
    assert (
        transport.interval_for(
            "campaign_stats",
            promotion.DefaultApi.adv_v3_fullstats_get_without_preload_content,
        )
        == 20
    )
    assert (
        transport.interval_for(
            "search_clusters", promotion.DefaultApi.adv_v0_normquery_list_post
        )
        == 6
    )
    assert (
        transport.interval_for(
            "minimum_campaign_bids", promotion.DefaultApi.api_advert_v1_bids_min_post
        )
        == 3
    )
    assert (
        transport.interval_for(
            "list_cards", items.DefaultApi.content_v2_get_cards_list_post
        )
        == 0.6
    )


def test_sdk_client_has_no_underlying_automatic_retries() -> None:
    from wb_mcp.gateway import _create_sdk_clients

    client = _create_sdk_clients("not-a-real-token")["promotion"]
    transport.instrument_client(client)
    api = getattr(client, "api_client", None)
    assert api is not None
    assert api.rest_client.pool_manager.connection_pool_kw["retries"] is False


def test_http_hook_logs_only_allowlisted_metadata(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("WB_REQUEST_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(transport, "THROTTLE", transport.Throttle(clock=lambda: 100))
    response = SimpleNamespace(
        status=429,
        headers={
            "X-Ratelimit-Retry": "17",
            "Authorization": "SECRET",
            "Set-Cookie": "SECRET",
        },
    )
    calls: list[object] = []
    rest = SimpleNamespace(
        request=lambda *args, **kwargs: calls.append(args) or response
    )
    api = SimpleNamespace(api_client=SimpleNamespace(rest_client=rest))
    transport.instrument_client(api)
    with transport.request_policy("search_clusters", lambda: None):
        assert (
            rest.request(
                "POST",
                "https://advert-api.wildberries.ru/adv/v0/normquery/list?token=SECRET",
                headers={"Authorization": "SECRET"},
                body={"secret": "SECRET"},
            )
            is response
        )
    assert len(calls) == 1
    log = transport.read_request_log(datetime.now().astimezone().date())
    row = json.loads(log)
    assert row["status"] == 429
    assert row["path"] == "/adv/v0/normquery/list"
    assert row["rate_headers"] == {"x-ratelimit-retry": "17"}
    assert "SECRET" not in log


def test_retry_after_header_wins_over_backoff() -> None:
    class Limited(Exception):
        status = 429
        headers: ClassVar[dict[str, str]] = {"Retry-After": "37"}

    calls: list[int] = []

    def read():
        calls.append(1)
        if len(calls) == 1:
            raise Limited()
        return {"ok": True}

    delays: list[float] = []
    gateway = WildberriesGateway(
        "secret",
        clients={"general": SimpleNamespace(get_v1_seller_info=read)},
        sleep=delays.append,
    )
    assert gateway.read("seller_profile", {}) == {"ok": True}
    assert delays == [37.0]


def test_error_classification_never_echoes_body_or_token() -> None:
    class Failure(Exception):
        status = 404
        body = "method is deprecated SECRET"

    result = WildberriesGateway._sdk_error("campaign_bids", Failure()).as_dict()
    assert result["kind"] == "deprecated_on_wb"
    assert "SECRET" not in json.dumps(result)
    Failure.status = 403
    Failure.body = "scope is not allowed SECRET"
    assert (
        WildberriesGateway._sdk_error("campaign_bids", Failure()).kind == "token_scope"
    )
    Failure.status = 400
    Failure.body = "SECRET"
    result = WildberriesGateway._sdk_error("campaign_bids", Failure()).as_dict()
    assert result["kind"] == "wb_rejected"
    assert result["diagnosis"]
    assert "SECRET" not in json.dumps(result)


def test_request_log_date_rejects_path_traversal() -> None:
    with pytest.raises(ValueError):
        transport.read_request_log("../../secret")


def test_basic_token_uses_its_own_swagger_quota() -> None:
    from wildberries_sdk import promotion

    assert (
        transport.interval_for(
            "campaign_stats",
            promotion.DefaultApi.adv_v3_fullstats_get_without_preload_content,
            "basic",
        )
        == 3600
    )


def test_polling_read_does_not_retry_and_rejects_late_throttle_slot() -> None:
    calls: list[int] = []

    class Unavailable(Exception):
        status = 503

    def read():
        calls.append(1)
        raise Unavailable()

    gateway = WildberriesGateway(
        "secret",
        clients={"promotion": SimpleNamespace(adv_v1_promotion_count_get=read)},
        sleep=lambda _: pytest.fail("single observation must not retry"),
    )
    with pytest.raises(WBError, match="temporarily unavailable"):
        gateway.read_once("campaign_counts", {}, timeout_sec=0.1)
    assert len(calls) == 1
    throttle = transport.Throttle(clock=lambda: 100)
    throttle.wait("counts", 60)
    with pytest.raises(TimeoutError):
        throttle.wait("counts", 60, deadline=101)


def test_scope_diagnosis_decodes_only_public_permission_bits() -> None:
    import base64

    class Denied(Exception):
        status = 403
        body = "scope is not allowed SECRET"

    def read():
        raise Denied()

    claims = {"s": (1 << 6) | (1 << 30), "sid": "SECRET", "acc": 3}
    token = (
        "x."
        + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        + ".x"
    )
    gateway = WildberriesGateway(
        token, clients={"general": SimpleNamespace(get_v1_seller_info=read)}
    )
    with pytest.raises(WBError) as caught:
        gateway.read("seller_profile", {})
    diagnosis = caught.value.as_dict()["diagnosis"]
    assert isinstance(diagnosis, dict)
    assert diagnosis["enabled_categories"] == ["promotion"]
    assert diagnosis["read_only"] is True
    assert "SECRET" not in json.dumps(diagnosis)


def test_sleeping_throttle_rechecks_later_retry_after() -> None:
    now = [100.0]
    waits: list[float] = []
    throttle = transport.Throttle(clock=lambda: now[0])
    throttle.wait("clusters", 6)

    def sleeping(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds
        if len(waits) == 1:
            throttle.defer("clusters", 20)

    throttle.wait("clusters", 6, sleeping)
    assert waits == [6, 20]
    assert now[0] == 126


def test_rejected_ad_write_attaches_fresh_facts_without_repeating_write() -> None:
    writes: list[int] = []
    reads: list[str] = []

    class Rejected(Exception):
        status = 400

    def write(**kwargs):
        writes.append(1)
        raise Rejected()

    class Gateway(WildberriesGateway):
        def read_once(self, operation, payload, timeout_sec) -> dict[str, object]:
            reads.append(operation)
            assert 0 < timeout_sec <= 10
            if operation == "get_campaign":
                return {
                    "adverts": [
                        {
                            "id": 77,
                            "status": 11,
                            "settings": {
                                "payment_type": "cpm",
                                "placements": {
                                    "search": False,
                                    "recommendations": True,
                                },
                            },
                            "nm_settings": [{"nm_id": 2}],
                        }
                    ]
                }
            assert operation == "minimum_campaign_bids"
            return {
                "bids": [
                    {
                        "nm_id": 2,
                        "bids": [
                            {
                                "type": "search",
                                "value": 15000,
                                "currency": "RUB",
                                "secret": "SECRET",
                            }
                        ],
                    }
                ]
            }

    gateway = Gateway(
        "secret", clients={"promotion": SimpleNamespace(api_advert_v1_bids_patch=write)}
    )
    with pytest.raises(WBError) as caught:
        gateway.write(
            "update_bids",
            {
                "campaign_id": 77,
                "bids": [{"nm_id": 2, "bid_kopecks": 10000, "placement": "search"}],
            },
        )
    diagnosis = caught.value.diagnosis
    assert diagnosis is not None
    campaigns = diagnosis["campaigns"]
    assert isinstance(campaigns, list)
    row = campaigns[0]
    assert row["status"] == 11
    assert row["placements"] == {"search": False, "recommendations": True}
    assert row["minimum_bids"][0]["value"] == 15000
    assert writes == [1]
    assert reads == ["get_campaign", "minimum_campaign_bids"]
    assert "SECRET" not in json.dumps(diagnosis)


def test_rejected_ad_read_never_triggers_recursive_diagnosis() -> None:
    calls: list[str] = []

    class Rejected(Exception):
        status = 400

    def read(**kwargs):
        calls.append("read")
        raise Rejected()

    gateway = WildberriesGateway(
        "secret", clients={"promotion": SimpleNamespace(api_advert_v2_adverts_get=read)}
    )
    with pytest.raises(WBError) as caught:
        gateway.read("get_campaign", {"campaign_id": 77})
    assert caught.value.kind == "wb_rejected"
    assert calls == ["read"]
    assert "campaigns" not in (caught.value.diagnosis or {})


def test_raw_error_status_keeps_safe_classification_and_retry_delay() -> None:
    from datetime import date

    reads: list[int] = []
    released: list[int] = []
    delays: list[float] = []
    status = [404]

    class Raw:
        headers: ClassVar[dict[str, str]] = {
            "Retry-After": "37",
            "Authorization": "SECRET",
        }

        @property
        def status(self):
            return status[0]

        def read(self, amount):
            reads.append(amount)
            return b'{"detail":"method is deprecated; scope is not allowed SECRET"}'

        def release_conn(self):
            released.append(1)

    gateway = WildberriesGateway(
        "secret",
        clients={
            "promotion": SimpleNamespace(
                adv_v3_fullstats_get_without_preload_content=lambda **kwargs: Raw()
            )
        },
        sleep=delays.append,
    )
    payload = {
        "campaign_ids": [77],
        "date_from": date(2026, 11, 20),
        "date_to": date(2026, 11, 21),
    }
    with pytest.raises(WBError) as deprecated:
        gateway.read("campaign_stats", payload)
    assert deprecated.value.kind == "deprecated_on_wb"
    status[0] = 403
    with pytest.raises(WBError) as scope:
        gateway.read("campaign_stats", payload)
    assert scope.value.kind == "token_scope"
    assert scope.value.diagnosis is not None
    assert scope.value.diagnosis["required_category"] == "promotion"
    status[0] = 429
    with pytest.raises(WBError) as limited:
        gateway.read("campaign_stats", payload)
    assert limited.value.as_dict()["retry_after_seconds"] == 37
    assert delays == [37, 40, 60]
    assert reads == [16_385] * 6
    assert len(released) == 6
    assert "SECRET" not in json.dumps(limited.value.as_dict())
    assert "Authorization" not in json.dumps(limited.value.as_dict())


def test_raw_read_retries_http_error_before_decoding_success() -> None:
    from datetime import date

    attempts: list[int] = []
    released: list[int] = []
    delays: list[float] = []

    class Raw:
        headers: ClassVar[dict[str, str]] = {"Retry-After": "37"}

        @property
        def status(self):
            return 429 if len(attempts) == 1 else 200

        def read(self, amount):
            return (
                b'{"secret":"SECRET"}' if self.status == 429 else b'[{"advertId":77}]'
            )

        def release_conn(self):
            released.append(1)

    def read(**kwargs):
        attempts.append(1)
        return Raw()

    gateway = WildberriesGateway(
        "secret",
        clients={
            "promotion": SimpleNamespace(
                adv_v3_fullstats_get_without_preload_content=read
            )
        },
        sleep=delays.append,
    )
    result = gateway.read(
        "campaign_stats",
        {
            "campaign_ids": [77],
            "date_from": date(2026, 11, 20),
            "date_to": date(2026, 11, 21),
        },
    )
    assert result == {"data": [{"advertId": 77}]}
    assert delays == [37]
    assert attempts == [1, 1]
    assert released == [1, 1]
