import io
import json

from pytest import MonkeyPatch
from wildberries_sdk import promotion

from wb_mcp.gateway import CurrentPromotionApi, WildberriesGateway


def test_current_budget_uses_authenticated_sdk_post_and_preserves_single_total(
    monkeypatch: MonkeyPatch,
):
    calls = []
    client = CurrentPromotionApi(
        promotion.ApiClient(
            promotion.Configuration(api_key={"HeaderApiKey": "test-key"})
        )
    )

    def post(
        method,
        url,
        header_params=None,
        body=None,
        post_params=None,
        _request_timeout=None,
    ):
        assert method == "POST"
        assert url == "https://advert-api.wildberries.ru/api/advert/v2/budget"
        assert header_params is not None
        assert header_params["Authorization"] == "test-key"
        calls.append(body)
        response = io.BytesIO(
            json.dumps(
                {"adverts": [{"advertId": 1, "currency": "RUB", "total": 4500}]}
            ).encode()
        )
        return response

    monkeypatch.setattr(client.api_client, "call_api", post)
    gateway = WildberriesGateway("test-key", clients={"promotion": client})
    batch = gateway.read("campaigns_budgets", {"campaign_ids": [1, 2]})
    adverts = batch["adverts"]
    assert isinstance(adverts, list)
    assert adverts[0]["total"] == 4500
    assert gateway.read("campaign_budget", {"campaign_id": 1})["total"] == 4500
    missing = gateway.read("campaign_budget", {"campaign_id": 2})
    assert missing["total"] is None
    assert "omitted" in str(missing["reason"])
    assert calls == [{"advertIds": [1, 2]}, {"advertIds": [1]}, {"advertIds": [2]}]
