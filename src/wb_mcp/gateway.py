"""Safe, named dispatch for generated Wildberries SDK clients."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from time import monotonic
from time import sleep as _default_sleep
from types import MappingProxyType
from typing import Final, TypeAlias, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from wildberries_sdk import (
    analytics,
    communications,
    finances,
    general,
    items,
    orders_fbs,
    promotion,
    rates,
    reports,
)

from .transport import instrument_client, request_policy, retry_after

JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)
PayloadAdapter: TypeAlias = Callable[[Mapping[str, object]], Mapping[str, object]]
MAX_RAW_RESPONSE_BYTES: Final = 128 * 1024 * 1024
RETRY_ATTEMPTS: Final = 3
RETRY_BASE_DELAY_SECONDS: Final = 2.0
_RETRYABLE_KINDS: Final = frozenset({"rate_limited", "service_unavailable"})
# ponytail: WB allows ~1 call/min on fullstats; wait it out instead of erroring.
SLOW_RATE_LIMIT_DELAY_SECONDS: Final = 20.0
_SLOW_RATE_LIMIT_OPERATIONS: Final = frozenset({"campaign_stats", "campaign_counts"})
_CARD_UPDATE_SNAPSHOT_FIELDS: Final = frozenset(
    {"brand", "title", "description", "dimensions", "characteristics"}
)
_CARD_UPDATE_DIMENSION_FIELDS: Final = frozenset(
    {"length", "width", "height", "weightBrutto"}
)


@dataclass(frozen=True)
class Operation:
    """One named SDK operation that the MCP server is allowed to call."""

    client: str
    method: str
    mutation: bool = False
    payload_adapter: PayloadAdapter | None = None
    raw_json: bool = False


class WBError(Exception):
    """A compact error that is safe to expose through an MCP tool."""

    def __init__(
        self,
        *,
        operation: str,
        kind: str,
        message: str,
        retryable: bool,
        diagnosis: dict[str, object] | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.kind = kind
        self.message = message
        self.retryable = retryable
        self.diagnosis = diagnosis
        self.retry_after_seconds = retry_after_seconds

    def as_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "operation": self.operation,
            "kind": self.kind,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.diagnosis is not None:
            result["diagnosis"] = self.diagnosis
        if self.retry_after_seconds is not None:
            result["retry_after_seconds"] = self.retry_after_seconds
        return result


class _RawResponseStatusError(Exception):
    """Carry only status, known classification phrases and safe retry delay."""

    def __init__(self, status: int, body: bytes, headers: object) -> None:
        self.status = status
        text = body[:16_384].decode("utf-8", errors="replace").lower()
        self.body = " ".join(
            phrase
            for phrase in ("method is deprecated", "scope is not allowed")
            if phrase in text
        )
        self.headers = {"Retry-After": retry_after(headers)}
        super().__init__("Wildberries returned an unsuccessful HTTP status.")


def _read_raw_json_response(response: object) -> object:
    """Decode bounded raw responses within the same retry/error boundary as HTTP."""
    transport = getattr(response, "response", response)
    read = getattr(transport, "read", None)
    release = getattr(transport, "release_conn", None)
    if not callable(read):
        raise TypeError("SDK raw response cannot be read")
    try:
        status = getattr(response, "status", None)
        unsuccessful = isinstance(status, int) and not 200 <= status < 300
        body = read(16_385 if unsuccessful else MAX_RAW_RESPONSE_BYTES + 1)
        if unsuccessful and isinstance(status, int):
            raise _RawResponseStatusError(
                status,
                body if isinstance(body, bytes) else b"",
                getattr(response, "headers", {}),
            )
        if not isinstance(body, bytes) or len(body) > MAX_RAW_RESPONSE_BYTES:
            raise ValueError("SDK raw response has an invalid size")
        return json.loads(body)
    finally:
        if callable(release):
            release()


def _adapt_price_upload(payload: Mapping[str, object]) -> Mapping[str, object]:
    """Build the generated request object for the named price-upload operation."""

    _allow_only(payload, {"items"})
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or len(raw_items) > 1_000:
        raise ValueError("price upload items are invalid")

    for item in raw_items:
        if not isinstance(item, Mapping):
            raise ValueError("price upload item is invalid")
        if item.get("price") is None and item.get("discount") is None:
            raise ValueError("price upload item lacks both price and discount")

    request = items.ApiV2UploadTaskPostRequest.model_validate({"data": raw_items})
    return {"api_v2_upload_task_post_request": request}


def _require_empty_payload(payload: Mapping[str, object]) -> Mapping[str, object]:
    """Reject user input for SDK operations that take no public arguments."""

    if payload:
        raise ValueError("operation takes no payload")
    return {}


def _allow_only(payload: Mapping[str, object], allowed: set[str]) -> None:
    """Reject unknown public arguments before they can reach generated clients."""

    if any(key not in allowed for key in payload):
        raise ValueError("payload has unsupported fields")


def _require_value(payload: Mapping[str, object], key: str) -> object:
    """Return a required public field without exposing its value on failure."""

    value = payload.get(key)
    if value is None:
        raise ValueError("payload lacks a required field")
    return value


def _require_int(payload: Mapping[str, object], key: str) -> int:
    value = _require_value(payload, key)
    if type(value) is not int:
        raise ValueError("payload field must be an integer")
    return value


def _require_str(payload: Mapping[str, object], key: str) -> str:
    value = _require_value(payload, key)
    if not isinstance(value, str) or not value:
        raise ValueError("payload field must be a non-empty string")
    return value


def _require_list(payload: Mapping[str, object], key: str) -> list[object]:
    value = _require_value(payload, key)
    if not isinstance(value, list):
        raise ValueError("payload field must be a list")
    return value


def _copy_optional(
    arguments: Mapping[str, object],
    payload: Mapping[str, object],
    *keys: str,
) -> dict[str, object]:
    """Copy explicit, non-null public fields into generated SDK arguments."""

    result = dict(arguments)
    for key in keys:
        if key in payload and payload[key] is not None:
            result[key] = payload[key]
    return result


def _adapt_list_cards(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"settings", "locale"})
    request = items.ContentV2GetCardsListPostRequest.model_validate(
        {"settings": payload.get("settings")}
    )
    return _copy_optional(
        {"content_v2_get_cards_list_post_request": request}, payload, "locale"
    )


def _adapt_card_schema_parents(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"locale"})
    return _copy_optional({}, payload, "locale")


def _adapt_card_schema_subjects(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"locale", "name", "limit", "offset", "parent_id"})
    return _copy_optional({}, payload, "locale", "name", "limit", "offset", "parent_id")


def _adapt_card_schema_characteristics(
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    _allow_only(payload, {"subject_id", "locale"})
    arguments = {"subject_id": _require_int(payload, "subject_id")}
    return _copy_optional(arguments, payload, "locale")


def _adapt_card_errors(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"cursor", "order", "locale"})
    request = items.RequestPublicViewerPublicErrorsTableListV2.model_validate(
        {"cursor": payload.get("cursor"), "order": payload.get("order")}
    )
    return _copy_optional(
        {"request_public_viewer_public_errors_table_list_v2": request},
        payload,
        "locale",
    )


def _adapt_list_prices(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"limit", "offset", "filter_nm_id"})
    arguments = {"limit": _require_int(payload, "limit")}
    return _copy_optional(arguments, payload, "offset", "filter_nm_id")


def _adapt_get_stocks(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"warehouse_id", "chrt_ids"})
    request = items.ApiV3StocksWarehouseIdPostRequest.model_validate(
        {"chrtIds": _require_list(payload, "chrt_ids")}
    )
    return {
        "warehouse_id": _require_int(payload, "warehouse_id"),
        "api_v3_stocks_warehouse_id_post_request": request,
    }


def _adapt_list_orders(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"limit", "next", "date_from", "date_to"})
    arguments = {
        "limit": _require_int(payload, "limit"),
        "next": _require_int(payload, "next"),
    }
    return _copy_optional(arguments, payload, "date_from", "date_to")


def _adapt_order_stickers(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"type", "width", "height", "order_ids"})
    order_ids = _require_list(payload, "order_ids")
    if not order_ids:
        raise ValueError("stickers require at least one order")
    request = orders_fbs.ApiV3OrdersStickersPostRequest.model_validate(
        {"orders": order_ids}
    )
    return {
        "type": _require_str(payload, "type"),
        "width": _require_int(payload, "width"),
        "height": _require_int(payload, "height"),
        "api_v3_orders_stickers_post_request": request,
    }


def _adapt_list_supplies(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"limit", "next"})
    return {
        "limit": _require_int(payload, "limit"),
        "next": _require_int(payload, "next"),
    }


def _adapt_get_supply(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"supply_id"})
    return {"supply_id": _require_str(payload, "supply_id")}


def _adapt_get_supply_barcode(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"supply_id", "type"})
    return {
        "supply_id": _require_str(payload, "supply_id"),
        "type": _require_str(payload, "type"),
    }


def _adapt_update_cards(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"cards"})
    cards = _require_list(payload, "cards")
    if not cards or len(cards) > 3_000:
        raise ValueError("card update items are invalid")
    requests = []
    for card in cards:
        if not isinstance(card, Mapping):
            raise ValueError("card update item is invalid")
        # ponytail: reject partial updates; callers must preflight the live card
        # instead of relying on WB to merge omitted Content API fields.
        if _CARD_UPDATE_SNAPSHOT_FIELDS.difference(card):
            raise ValueError("card update requires a complete content snapshot")
        dimensions = card["dimensions"]
        if not isinstance(
            dimensions, Mapping
        ) or _CARD_UPDATE_DIMENSION_FIELDS.difference(dimensions):
            raise ValueError("card update dimensions must be complete")
        characteristics = card["characteristics"]
        if not isinstance(characteristics, list) or not characteristics:
            raise ValueError("card update characteristics must not be empty")
        card_payload = dict(card)
        card_payload.setdefault("kizMarked", None)
        requests.append(
            items.ContentV2CardsUpdatePostRequestInner.model_validate(card_payload)
        )
    return {"content_v2_cards_update_post_request_inner": requests}


def _adapt_save_media(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"nm_id", "media_urls"})
    media_urls = _require_list(payload, "media_urls")
    if not media_urls or not all(isinstance(url, str) and url for url in media_urls):
        raise ValueError("media URLs are invalid")
    request = items.ContentV3MediaSavePostRequest.model_validate(
        {"nmId": _require_int(payload, "nm_id"), "data": media_urls}
    )
    return {"content_v3_media_save_post_request": request}


def _adapt_set_stocks(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"warehouse_id", "stocks"})
    stocks = _require_list(payload, "stocks")
    if not stocks:
        raise ValueError("stocks must not be empty")
    request = items.ApiV3StocksWarehouseIdPutRequest.model_validate({"stocks": stocks})
    return {
        "warehouse_id": _require_int(payload, "warehouse_id"),
        "api_v3_stocks_warehouse_id_put_request": request,
    }


def _adapt_create_warehouse(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"name", "office_id"})
    request = items.ApiV3WarehousesPostRequest.model_validate(
        {
            "name": _require_str(payload, "name"),
            "officeId": _require_int(payload, "office_id"),
        }
    )
    return {"api_v3_warehouses_post_request": request}


def _adapt_update_warehouse(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"warehouse_id", "name", "office_id"})
    request = items.ApiV3WarehousesPostRequest.model_validate(
        {
            "name": _require_str(payload, "name"),
            "officeId": _require_int(payload, "office_id"),
        }
    )
    return {
        "warehouse_id": _require_int(payload, "warehouse_id"),
        "api_v3_warehouses_post_request": request,
    }


def _adapt_delete_warehouse(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"warehouse_id"})
    return {"warehouse_id": _require_int(payload, "warehouse_id")}


def _adapt_get_order_statuses(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"order_ids"})
    order_ids = _require_list(payload, "order_ids")
    if not order_ids:
        raise ValueError("order IDs must not be empty")
    request = orders_fbs.ApiV3OrdersStatusPostRequest.model_validate(
        {"orders": order_ids}
    )
    return {"api_v3_orders_status_post_request": request}


def _adapt_cancel_order(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"order_id"})
    return {"order_id": _require_int(payload, "order_id")}


def _adapt_create_supply(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"name"})
    request = orders_fbs.ApiV3SuppliesPostRequest.model_validate(
        {"name": _require_str(payload, "name")}
    )
    return {"api_v3_supplies_post_request": request}


def _adapt_attach_supply_orders(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"supply_id", "order_ids"})
    order_ids = _require_list(payload, "order_ids")
    if not order_ids:
        raise ValueError("supply order IDs must not be empty")
    request = (
        orders_fbs.ApiMarketplaceV3SuppliesSupplyIdOrdersPatchRequest.model_validate(
            {"orders": order_ids}
        )
    )
    return {
        "supply_id": _require_str(payload, "supply_id"),
        "api_marketplace_v3_supplies_supply_id_orders_patch_request": request,
    }


def _adapt_supply_id(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"supply_id"})
    return {"supply_id": _require_str(payload, "supply_id")}


def _require_date(payload: Mapping[str, object], key: str) -> date:
    value = _require_value(payload, key)
    if not isinstance(value, date):
        raise ValueError("payload field must be a date")
    return value


def _adapt_tariffs_commission(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"locale"})
    return _copy_optional({}, payload, "locale")


def _adapt_tariffs_by_date(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"date"})
    value = _require_value(payload, "date")
    if not isinstance(value, str) or not value:
        raise ValueError("tariff date is invalid")
    return {"var_date": value}


def _adapt_acceptance_coefficients(
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    _allow_only(payload, {"warehouse_ids"})
    warehouse_ids = payload.get("warehouse_ids")
    if warehouse_ids is None:
        return {}
    if not isinstance(warehouse_ids, list) or not all(
        type(warehouse_id) is int for warehouse_id in warehouse_ids
    ):
        raise ValueError("warehouse IDs are invalid")
    return {
        "warehouse_ids": ",".join(str(warehouse_id) for warehouse_id in warehouse_ids)
    }


def _join_ints(values: object, *, field: str, maximum: int = 50) -> str:
    if not isinstance(values, list) or not values or len(values) > maximum:
        raise ValueError(f"{field} are invalid")
    if not all(type(value) is int for value in values):
        raise ValueError(f"{field} are invalid")
    return ",".join(str(value) for value in values)


def _adapt_list_campaigns(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_ids", "statuses", "payment_type"})
    arguments: dict[str, object] = {}
    if "campaign_ids" in payload:
        arguments["ids"] = _join_ints(payload["campaign_ids"], field="campaign IDs")
    if "statuses" in payload:
        arguments["statuses"] = _join_ints(
            payload["statuses"], field="campaign statuses"
        )
    return _copy_optional(arguments, payload, "payment_type")


def _adapt_get_campaign(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id"})
    return {"ids": str(_require_int(payload, "campaign_id"))}


def _adapt_campaign_stats(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_ids", "date_from", "date_to"})
    return {
        "ids": _join_ints(payload.get("campaign_ids"), field="campaign IDs"),
        "begin_date": _require_date(payload, "date_from"),
        "end_date": _require_date(payload, "date_to"),
    }


def _adapt_campaign_spend_history(
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    _allow_only(payload, {"date_from", "date_to"})
    return {
        "var_from": _require_date(payload, "date_from"),
        "to": _require_date(payload, "date_to"),
    }


def _adapt_campaign_bids(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id", "nm_id"})
    return {
        "advert_id": _require_int(payload, "campaign_id"),
        "nm_id": _require_int(payload, "nm_id"),
    }


def _adapt_minimum_campaign_bids(
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    _allow_only(
        payload,
        {"campaign_id", "nm_ids", "payment_type", "placement_types"},
    )
    request = promotion.ApiAdvertV1BidsMinPostRequest.model_validate(
        {
            "advert_id": _require_int(payload, "campaign_id"),
            "nm_ids": _require_list(payload, "nm_ids"),
            "payment_type": _require_str(payload, "payment_type"),
            "placement_types": _require_list(payload, "placement_types"),
        }
    )
    return {"api_advert_v1_bids_min_post_request": request}


def _adapt_campaign_id(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id"})
    return {"id": _require_int(payload, "campaign_id")}


def _adapt_campaigns_budgets(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_ids"})
    ids = _require_list(payload, "campaign_ids")
    if not ids or len(ids) > 50 or any(type(i) is not int or i <= 0 for i in ids):
        raise ValueError("campaign_ids must contain 1 to 50 positive integers")
    return {"advert_ids": list(dict.fromkeys(ids))}


def _adapt_single_budget(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id"})
    return _adapt_campaigns_budgets(
        {"campaign_ids": [_require_int(payload, "campaign_id")]}
    )


def _adapt_search_cluster_stats(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"date_from", "date_to", "items"})
    request = promotion.V1GetNormQueryStatsRequest.model_validate(
        {
            "from": _require_date(payload, "date_from"),
            "to": _require_date(payload, "date_to"),
            "items": [
                {"advertId": pair["advert_id"], "nmId": pair["nm_id"]}
                for pair in _require_cluster_pairs(payload)
            ],
        }
    )
    return {"v1_get_norm_query_stats_request": request}


def _adapt_search_clusters(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id", "nm_id"})
    request = promotion.V0GetNormQueryListRequest.model_validate(
        {
            "items": [
                {
                    "advertId": _require_int(payload, "campaign_id"),
                    "nmId": _require_int(payload, "nm_id"),
                }
            ]
        }
    )
    return {"v0_get_norm_query_list_request": request}


def _require_cluster_pairs(payload: Mapping[str, object]) -> list[dict[str, int]]:
    """Normalise a list of {campaign_id, nm_id} pairs for normquery endpoints."""

    raw_items = _require_list(payload, "items")
    if not raw_items:
        raise ValueError("cluster items must not be empty")
    if len(raw_items) > 100:
        raise ValueError("cluster items exceed the documented maximum of 100")
    pairs: list[dict[str, int]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            raise ValueError("cluster item is invalid")
        _allow_only(item, {"campaign_id", "nm_id"})
        pairs.append(
            {
                "advert_id": _require_int(item, "campaign_id"),
                "nm_id": _require_int(item, "nm_id"),
            }
        )
    return pairs


def _adapt_get_minus_phrases(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"items"})
    request = promotion.V0GetNormQueryMinusRequest.model_validate(
        {"items": _require_cluster_pairs(payload)}
    )
    return {"v0_get_norm_query_minus_request": request}


def _adapt_get_cluster_bids(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"items"})
    request = promotion.V0GetNormQueryBidsRequest.model_validate(
        {"items": _require_cluster_pairs(payload)}
    )
    return {"v0_get_norm_query_bids_request": request}


def _require_cluster_bid_items(
    payload: Mapping[str, object], *, with_bid: bool
) -> list[dict[str, object]]:
    """Normalise per-cluster bid rows shared by the set and delete endpoints."""

    raw_bids = _require_list(payload, "bids")
    if not raw_bids:
        raise ValueError("cluster bids must not be empty")
    if len(raw_bids) > 100:
        raise ValueError("cluster bids exceed the documented maximum of 100")
    allowed = {"campaign_id", "nm_id", "norm_query"}
    if with_bid:
        allowed = allowed | {"bid_kopecks"}
    rows: list[dict[str, object]] = []
    for item in raw_bids:
        if not isinstance(item, Mapping):
            raise ValueError("cluster bid is invalid")
        _allow_only(item, allowed)
        row: dict[str, object] = {
            "advert_id": _require_int(item, "campaign_id"),
            "nm_id": _require_int(item, "nm_id"),
            "norm_query": _require_str(item, "norm_query"),
        }
        if with_bid:
            bid = _require_int(item, "bid_kopecks")
            if bid <= 0:
                raise ValueError("cluster bid must be positive")
            row["bid_kopecks"] = bid
        rows.append(row)
    return rows


def _adapt_update_cluster_bids(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"bids"})
    request = promotion.V1SetNormQueryBidsRequest.model_validate(
        {
            "bids": [
                {
                    "advertId": row["advert_id"],
                    "nmId": row["nm_id"],
                    "normQuery": row["norm_query"],
                    "bidMinorUnits": row["bid_kopecks"],
                }
                for row in _require_cluster_bid_items(payload, with_bid=True)
            ]
        }
    )
    return {"v1_set_norm_query_bids_request": request}


def _adapt_reset_cluster_bids(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"bids"})
    request = promotion.V0DeleteNormQueryBidsRequest.model_validate(
        {"bids": _require_cluster_bid_items(payload, with_bid=False)}
    )
    return {"v0_delete_norm_query_bids_request": request}


def _adapt_budget_deposits(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"date_from", "date_to"})
    return {
        "var_from": _require_date(payload, "date_from"),
        "to": _require_date(payload, "date_to"),
    }


def _adapt_list_sales(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"date_from", "flag"})
    arguments: dict[str, object] = {
        "date_from": _require_str(payload, "date_from"),
    }
    return _copy_optional(arguments, payload, "flag")


def _adapt_sales_funnel(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"nm_ids", "date_from", "date_to"})
    request = analytics.ItemsRequest.model_validate(
        {
            "selectedPeriod": {
                "start": _require_date(payload, "date_from"),
                "end": _require_date(payload, "date_to"),
            },
            "nmIds": _require_list(payload, "nm_ids"),
        }
    )
    return {"items_request": request}


def _adapt_search_queries(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"nm_ids", "date_from", "date_to", "limit", "offset"})
    request = analytics.MainRequest.model_validate(
        {
            "currentPeriod": {
                "start": _require_date(payload, "date_from"),
                "end": _require_date(payload, "date_to"),
            },
            "nmIds": _require_list(payload, "nm_ids"),
            "positionCluster": "all",
            "orderBy": {"field": "avgPosition", "mode": "asc"},
            "limit": payload.get("limit", 100),
            "offset": payload.get("offset", 0),
        }
    )
    return {"main_request": request}


def _adapt_stock_analytics(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"nm_ids", "date_from", "date_to", "stock_type"})
    request = analytics.CommonShippingOfficeFilters.model_validate(
        {
            "nmIDs": _require_list(payload, "nm_ids"),
            "currentPeriod": {
                "start": _require_date(payload, "date_from"),
                "end": _require_date(payload, "date_to"),
            },
            "stockType": payload.get("stock_type", ""),
            "skipDeletedNm": False,
        }
    )
    return {"body": request}


def _adapt_stock_products(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(
        payload,
        {
            "nm_ids",
            "subject_id",
            "brand_name",
            "tag_id",
            "date_from",
            "date_to",
            "stock_type",
            "skip_deleted_nm",
            "order_field",
            "order_mode",
            "availability_filters",
            "limit",
            "offset",
        },
    )
    request = analytics.TableItemRequest.model_validate(
        {
            "nmIDs": payload.get("nm_ids"),
            "subjectID": payload.get("subject_id"),
            "brandName": payload.get("brand_name"),
            "tagID": payload.get("tag_id"),
            "currentPeriod": {
                "start": _require_date(payload, "date_from"),
                "end": _require_date(payload, "date_to"),
            },
            "stockType": payload.get("stock_type", ""),
            "skipDeletedNm": payload.get("skip_deleted_nm", True),
            "orderBy": {
                "field": payload.get("order_field", "stockCount"),
                "mode": payload.get("order_mode", "asc"),
            },
            "availabilityFilters": payload.get("availability_filters", []),
            "limit": payload.get("limit", 1000),
            "offset": payload.get("offset", 0),
        }
    )
    return {"table_item_request": request}


def _adapt_wb_warehouse_stocks(
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    _allow_only(payload, {"nm_ids", "chrt_ids", "limit", "offset"})
    request = analytics.InventoryRequest.model_validate(
        {
            "nmIds": payload.get("nm_ids"),
            "chrtIds": payload.get("chrt_ids"),
            "limit": payload.get("limit", 250_000),
            "offset": payload.get("offset", 0),
        }
    )
    return {"inventory_request": request}


def _adapt_report_status(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"download_ids"})
    raw_ids = payload.get("download_ids")
    if raw_ids is None:
        return {}
    if not isinstance(raw_ids, list):
        raise ValueError("report download IDs are invalid")
    try:
        return {"filter_download_ids": [UUID(str(value)) for value in raw_ids]}
    except (TypeError, ValueError) as error:
        raise ValueError("report download IDs are invalid") from error


def _adapt_financial_documents(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(
        payload,
        {
            "locale",
            "begin_date",
            "end_date",
            "sort",
            "order",
            "category",
            "limit",
            "offset",
        },
    )
    arguments = _copy_optional(
        {},
        payload,
        "locale",
        "sort",
        "order",
        "category",
        "limit",
        "offset",
    )
    if "begin_date" in payload:
        arguments["begin_time"] = payload["begin_date"]
    if "end_date" in payload:
        arguments["end_time"] = payload["end_date"]
    return arguments


def _adapt_item_rating(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"nm_id", "date_from", "date_to"})
    request = analytics.ItemRatingRequest.model_validate(
        {
            "currentPeriod": {
                "start": _require_date(payload, "date_from"),
                "end": _require_date(payload, "date_to"),
            },
            "nmIds": [_require_int(payload, "nm_id")],
            "isNotIncludeNmsWithoutSales": False,
            "onlyShadowedNms": False,
            "orderBy": {"field": "feedbackRating", "mode": "desc"},
            "limit": 1,
            "offset": 0,
        }
    )
    return {"item_rating_request": request}


def _adapt_feedbacks(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(
        payload,
        {"is_answered", "take", "skip", "nm_id", "order", "date_from", "date_to"},
    )
    return _copy_optional(
        {
            "is_answered": payload.get("is_answered", False),
            "take": payload.get("take", 100),
            "skip": payload.get("skip", 0),
        },
        payload,
        "nm_id",
        "order",
        "date_from",
        "date_to",
    )


def _adapt_questions(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(
        payload,
        {"is_answered", "take", "skip", "nm_id", "order", "date_from", "date_to"},
    )
    return _copy_optional(
        {
            "is_answered": payload.get("is_answered", False),
            "take": payload.get("take", 100),
            "skip": payload.get("skip", 0),
        },
        payload,
        "nm_id",
        "order",
        "date_from",
        "date_to",
    )


def _adapt_chat_events(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"next"})
    return _copy_optional({}, payload, "next")


def _adapt_create_campaign(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(
        payload, {"name", "nm_ids", "bid_type", "payment_type", "placement_types"}
    )
    bid_type = payload.get("bid_type", "manual")
    placement_types = payload.get("placement_types")
    if bid_type == "manual" and placement_types is None:
        placement_types = ["search", "recommendations"]
    if bid_type == "unified" and placement_types is not None:
        raise ValueError("unified campaign cannot set placement types")
    request = promotion.AdvV2SeacatSaveAdPostRequest.model_validate(
        {
            "name": _require_str(payload, "name"),
            "nms": payload.get("nm_ids"),
            "bid_type": bid_type,
            "payment_type": payload.get("payment_type", "cpm"),
            "placement_types": placement_types,
        }
    )
    return {"adv_v2_seacat_save_ad_post_request": request}


def _adapt_rename_campaign(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id", "name"})
    request = promotion.AdvV0RenamePostRequest.model_validate(
        {
            "advertId": _require_int(payload, "campaign_id"),
            "name": _require_str(payload, "name"),
        }
    )
    return {"adv_v0_rename_post_request": request}


def _adapt_update_bids(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id", "bids"})
    bids = _require_list(payload, "bids")
    if not bids:
        raise ValueError("campaign bids must not be empty")
    request = promotion.ApiAdvertV1BidsPatchRequest.model_validate(
        {
            "bids": [
                {
                    "advert_id": _require_int(payload, "campaign_id"),
                    "nm_bids": bids,
                }
            ]
        }
    )
    return {"api_advert_v1_bids_patch_request": request}


def _adapt_set_minus_phrases(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id", "nm_id", "phrases"})
    phrases = _require_list(payload, "phrases")
    if not all(isinstance(phrase, str) and phrase for phrase in phrases):
        raise ValueError("minus phrases are invalid")
    request = promotion.V0SetMinusNormQueryRequest.model_validate(
        {
            "advert_id": _require_int(payload, "campaign_id"),
            "nm_id": _require_int(payload, "nm_id"),
            "norm_queries": phrases,
        }
    )
    return {"v0_set_minus_norm_query_request": request}


def _adapt_update_placements(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"campaigns"})
    rows: list[dict[str, object]] = []
    for item in _require_list(payload, "campaigns"):
        if not isinstance(item, Mapping):
            raise ValueError("campaigns are invalid")
        _allow_only(item, {"campaign_id", "search", "recommendations"})
        search, recs = item.get("search"), item.get("recommendations")
        if not isinstance(search, bool) or not isinstance(recs, bool):
            raise ValueError("placements must be booleans")
        if not (search or recs):
            # ponytail: both off = silent stop; use wb_plan_update_campaign pause.
            raise ValueError("at least one placement must stay enabled")
        rows.append(
            {
                "advert_id": _require_int(item, "campaign_id"),
                "placements": {"search": search, "recommendations": recs},
            }
        )
    request = promotion.AdvV0AuctionPlacementsPutRequest.model_validate(
        {"placements": rows}
    )
    return {"adv_v0_auction_placements_put_request": request}


def _adapt_start_report(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"nm_ids", "date_from", "date_to", "name"})
    raw_name = payload.get("name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise ValueError("report name is invalid")
    raw_nm_ids = _require_list(payload, "nm_ids")
    if not raw_nm_ids or not all(type(nm_id) is int for nm_id in raw_nm_ids):
        raise ValueError("report nm IDs are invalid")
    report = analytics.SalesFunnelItemReq(
        id=uuid4(),
        reportType="DETAIL_HISTORY_REPORT",
        userReportName=raw_name,
        params=analytics.SalesFunnelItemReqParams(
            nmIDs=cast(list[int], raw_nm_ids),
            startDate=_require_date(payload, "date_from"),
            endDate=_require_date(payload, "date_to"),
        ),
    )
    return {
        "api_v2_nm_report_downloads_post_request": analytics.ApiV2NmReportDownloadsPostRequest(
            report
        )
    }


def _adapt_reply_feedback(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"feedback_id", "text"})
    request = communications.ApiV1FeedbacksAnswerPostRequest.model_validate(
        {
            "id": _require_str(payload, "feedback_id"),
            "text": _require_str(payload, "text"),
        }
    )
    return {"api_v1_feedbacks_answer_post_request": request}


def _adapt_reply_question(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"question_id", "text"})
    answer = communications.ApiV1QuestionsPatchRequestOneOf1.model_validate(
        {
            "id": _require_str(payload, "question_id"),
            "answer": {"text": _require_str(payload, "text")},
            "state": "wbRu",
        }
    )
    return {
        "api_v1_questions_patch_request": communications.ApiV1QuestionsPatchRequest(
            answer
        )
    }


def _adapt_send_chat_message(payload: Mapping[str, object]) -> Mapping[str, object]:
    _allow_only(payload, {"reply_sign", "message"})
    return {
        "reply_sign": _require_str(payload, "reply_sign"),
        "message": _require_str(payload, "message"),
    }


def _adapt_deposit_campaign_budget(
    payload: Mapping[str, object],
) -> Mapping[str, object]:
    _allow_only(payload, {"campaign_id", "amount", "source_type"})
    amount = _require_int(payload, "amount")
    if amount < 1_000:
        raise ValueError("campaign budget deposit is below the documented minimum")
    source_type = payload.get("source_type", 1)
    if type(source_type) is not int or source_type not in {0, 1, 3}:
        raise ValueError("campaign budget source type is invalid")
    request = promotion.AdvV1BudgetDepositPostRequest.model_validate(
        {"sum": amount, "type": source_type}
    )
    return {
        "id": _require_int(payload, "campaign_id"),
        "adv_v1_budget_deposit_post_request": request,
    }


OPERATIONS: Final[Mapping[str, Operation]] = MappingProxyType(
    {
        "seller_profile": Operation(
            client="general",
            method="get_v1_seller_info",
            payload_adapter=_require_empty_payload,
        ),
        "set_prices": Operation(
            client="items",
            method="api_v2_upload_task_post",
            mutation=True,
            payload_adapter=_adapt_price_upload,
        ),
        "list_cards": Operation(
            client="items",
            method="content_v2_get_cards_list_post",
            payload_adapter=_adapt_list_cards,
        ),
        "card_schema_parents": Operation(
            client="items",
            method="content_v2_object_parent_all_get",
            payload_adapter=_adapt_card_schema_parents,
        ),
        "card_schema_subjects": Operation(
            client="items",
            method="content_v2_object_all_get",
            payload_adapter=_adapt_card_schema_subjects,
        ),
        "card_schema_characteristics": Operation(
            client="items",
            method="content_v2_object_charcs_subject_id_get",
            payload_adapter=_adapt_card_schema_characteristics,
        ),
        "list_card_errors": Operation(
            client="items",
            method="content_v2_cards_error_list_post",
            payload_adapter=_adapt_card_errors,
        ),
        "list_tags": Operation(
            client="items",
            method="content_v2_tags_get",
            payload_adapter=_require_empty_payload,
        ),
        "list_prices": Operation(
            client="items",
            method="api_v2_list_goods_filter_get",
            payload_adapter=_adapt_list_prices,
        ),
        "get_stocks": Operation(
            client="items",
            method="api_v3_stocks_warehouse_id_post",
            payload_adapter=_adapt_get_stocks,
        ),
        "list_warehouses": Operation(
            client="items",
            method="api_v3_warehouses_get",
            payload_adapter=_require_empty_payload,
        ),
        "list_orders": Operation(
            client="orders_fbs",
            method="api_v3_orders_get",
            payload_adapter=_adapt_list_orders,
        ),
        "list_new_orders": Operation(
            client="orders_fbs",
            method="api_v3_orders_new_get",
            payload_adapter=_require_empty_payload,
        ),
        "get_order_statuses": Operation(
            client="orders_fbs",
            method="api_v3_orders_status_post",
            payload_adapter=_adapt_get_order_statuses,
        ),
        "get_order_stickers": Operation(
            client="orders_fbs",
            method="api_v3_orders_stickers_post",
            payload_adapter=_adapt_order_stickers,
        ),
        "list_supplies": Operation(
            client="orders_fbs",
            method="api_v3_supplies_get",
            payload_adapter=_adapt_list_supplies,
        ),
        "get_supply": Operation(
            client="orders_fbs",
            method="api_v3_supplies_supply_id_get",
            payload_adapter=_adapt_get_supply,
        ),
        "get_supply_barcode": Operation(
            client="orders_fbs",
            method="api_v3_supplies_supply_id_barcode_get",
            payload_adapter=_adapt_get_supply_barcode,
        ),
        "update_cards": Operation(
            client="items",
            method="content_v2_cards_update_post",
            mutation=True,
            payload_adapter=_adapt_update_cards,
        ),
        "save_media": Operation(
            client="items",
            method="content_v3_media_save_post",
            mutation=True,
            payload_adapter=_adapt_save_media,
        ),
        "set_stocks": Operation(
            client="items",
            method="api_v3_stocks_warehouse_id_put",
            mutation=True,
            payload_adapter=_adapt_set_stocks,
        ),
        "create_warehouse": Operation(
            client="items",
            method="api_v3_warehouses_post",
            mutation=True,
            payload_adapter=_adapt_create_warehouse,
        ),
        "update_warehouse": Operation(
            client="items",
            method="api_v3_warehouses_warehouse_id_put",
            mutation=True,
            payload_adapter=_adapt_update_warehouse,
        ),
        "delete_warehouse": Operation(
            client="items",
            method="api_v3_warehouses_warehouse_id_delete",
            mutation=True,
            payload_adapter=_adapt_delete_warehouse,
        ),
        "cancel_order": Operation(
            client="orders_fbs",
            method="api_v3_orders_order_id_cancel_patch",
            mutation=True,
            payload_adapter=_adapt_cancel_order,
        ),
        "create_supply": Operation(
            client="orders_fbs",
            method="api_v3_supplies_post",
            mutation=True,
            payload_adapter=_adapt_create_supply,
        ),
        "attach_supply_orders": Operation(
            client="orders_fbs",
            method="api_marketplace_v3_supplies_supply_id_orders_patch",
            mutation=True,
            payload_adapter=_adapt_attach_supply_orders,
        ),
        "deliver_supply": Operation(
            client="orders_fbs",
            method="api_v3_supplies_supply_id_deliver_patch",
            mutation=True,
            payload_adapter=_adapt_supply_id,
        ),
        "delete_supply": Operation(
            client="orders_fbs",
            method="api_v3_supplies_supply_id_delete",
            mutation=True,
            payload_adapter=_adapt_supply_id,
        ),
        "tariffs_commission": Operation(
            client="rates",
            method="get_v1_tariffs_commission",
            payload_adapter=_adapt_tariffs_commission,
        ),
        "tariffs_box": Operation(
            client="rates",
            method="get_v1_tariffs_box",
            payload_adapter=_adapt_tariffs_by_date,
        ),
        "tariffs_pallet": Operation(
            client="rates",
            method="get_v1_tariffs_pallet",
            payload_adapter=_adapt_tariffs_by_date,
        ),
        "tariffs_return": Operation(
            client="rates",
            method="get_v1_tariffs_return",
            payload_adapter=_adapt_tariffs_by_date,
        ),
        "acceptance_coefficients": Operation(
            client="rates",
            method="get_v1_acceptance_coefficients",
            payload_adapter=_adapt_acceptance_coefficients,
        ),
        "campaign_counts": Operation(
            client="promotion",
            method="adv_v1_promotion_count_get",
            payload_adapter=_require_empty_payload,
        ),
        "list_campaigns": Operation(
            client="promotion",
            method="api_advert_v2_adverts_get",
            payload_adapter=_adapt_list_campaigns,
        ),
        "get_campaign": Operation(
            client="promotion",
            method="api_advert_v2_adverts_get",
            payload_adapter=_adapt_get_campaign,
        ),
        "campaign_stats": Operation(
            client="promotion",
            method="adv_v3_fullstats_get_without_preload_content",
            payload_adapter=_adapt_campaign_stats,
            raw_json=True,
        ),
        "campaign_spend_history": Operation(
            client="promotion",
            method="adv_v1_upd_get",
            payload_adapter=_adapt_campaign_spend_history,
        ),
        "campaign_bids": Operation(
            client="promotion",
            method="api_advert_v0_bids_recommendations_get",
            payload_adapter=_adapt_campaign_bids,
        ),
        "minimum_campaign_bids": Operation(
            client="promotion",
            method="api_advert_v1_bids_min_post",
            payload_adapter=_adapt_minimum_campaign_bids,
        ),
        "campaign_budget": Operation(
            client="promotion",
            method="api_advert_v2_budget_single_post",
            payload_adapter=_adapt_single_budget,
        ),
        "campaigns_budgets": Operation(
            client="promotion",
            method="api_advert_v2_budget_post",
            payload_adapter=_adapt_campaigns_budgets,
        ),
        "search_cluster_stats": Operation(
            client="promotion",
            method="adv_v1_normquery_stats_post",
            payload_adapter=_adapt_search_cluster_stats,
        ),
        "search_clusters": Operation(
            client="promotion",
            method="adv_v0_normquery_list_post",
            payload_adapter=_adapt_search_clusters,
        ),
        "minus_phrases": Operation(
            client="promotion",
            method="adv_v0_normquery_get_minus_post",
            payload_adapter=_adapt_get_minus_phrases,
        ),
        "cluster_bids": Operation(
            client="promotion",
            method="adv_v0_normquery_get_bids_post",
            payload_adapter=_adapt_get_cluster_bids,
        ),
        "adv_balance": Operation(
            client="promotion",
            method="adv_v1_balance_get",
            payload_adapter=_require_empty_payload,
        ),
        "budget_deposits": Operation(
            client="promotion",
            method="adv_v1_upd_get",
            payload_adapter=_adapt_budget_deposits,
        ),
        "list_sales": Operation(
            client="reports",
            method="api_v1_supplier_sales_get",
            payload_adapter=_adapt_list_sales,
        ),
        "sales_funnel": Operation(
            client="analytics",
            method="post_v3_sales_funnel_products",
            payload_adapter=_adapt_sales_funnel,
        ),
        "search_queries": Operation(
            client="analytics",
            method="api_v2_search_report_report_post",
            payload_adapter=_adapt_search_queries,
        ),
        "stock_analytics": Operation(
            client="analytics",
            method="api_v2_stocks_report_offices_post",
            payload_adapter=_adapt_stock_analytics,
        ),
        "stock_products": Operation(
            client="analytics",
            method="api_v2_stocks_report_products_products_post",
            payload_adapter=_adapt_stock_products,
        ),
        "wb_warehouse_stocks": Operation(
            client="analytics",
            method="post_v1_stocks_report_wb_warehouses",
            payload_adapter=_adapt_wb_warehouse_stocks,
        ),
        "report_status": Operation(
            client="analytics",
            method="api_v2_nm_report_downloads_get",
            payload_adapter=_adapt_report_status,
        ),
        "balance": Operation(
            client="finances",
            method="get_v1_account_balance",
            payload_adapter=_require_empty_payload,
        ),
        "financial_documents": Operation(
            client="finances",
            method="get_v1_documents_list",
            payload_adapter=_adapt_financial_documents,
        ),
        "item_rating": Operation(
            client="analytics",
            method="post_v2_item_rating_without_preload_content",
            payload_adapter=_adapt_item_rating,
            raw_json=True,
        ),
        "feedbacks": Operation(
            client="communications",
            method="api_v1_feedbacks_get",
            payload_adapter=_adapt_feedbacks,
        ),
        "questions": Operation(
            client="communications",
            method="api_v1_questions_get",
            payload_adapter=_adapt_questions,
        ),
        "chats": Operation(
            client="communications",
            method="api_v1_seller_chats_get",
            payload_adapter=_require_empty_payload,
        ),
        "chat_events": Operation(
            client="communications",
            method="api_v1_seller_events_get",
            payload_adapter=_adapt_chat_events,
        ),
        "create_campaign": Operation(
            client="promotion",
            method="adv_v2_seacat_save_ad_post",
            mutation=True,
            payload_adapter=_adapt_create_campaign,
        ),
        "start_campaign": Operation(
            client="promotion",
            method="adv_v0_start_get",
            mutation=True,
            payload_adapter=_adapt_campaign_id,
        ),
        "pause_campaign": Operation(
            client="promotion",
            method="adv_v0_pause_get",
            mutation=True,
            payload_adapter=_adapt_campaign_id,
        ),
        "stop_campaign": Operation(
            client="promotion",
            method="adv_v0_stop_get",
            mutation=True,
            payload_adapter=_adapt_campaign_id,
        ),
        "delete_campaign": Operation(
            client="promotion",
            method="adv_v0_delete_get",
            mutation=True,
            payload_adapter=_adapt_campaign_id,
        ),
        "rename_campaign": Operation(
            client="promotion",
            method="adv_v0_rename_post",
            mutation=True,
            payload_adapter=_adapt_rename_campaign,
        ),
        "update_bids": Operation(
            client="promotion",
            method="api_advert_v1_bids_patch",
            mutation=True,
            payload_adapter=_adapt_update_bids,
        ),
        "set_minus_phrases": Operation(
            client="promotion",
            method="adv_v0_normquery_set_minus_post",
            mutation=True,
            payload_adapter=_adapt_set_minus_phrases,
        ),
        "update_placements": Operation(
            client="promotion",
            method="adv_v0_auction_placements_put",
            mutation=True,
            payload_adapter=_adapt_update_placements,
        ),
        "update_cluster_bids": Operation(
            client="promotion",
            method="post_v1_normquery_bids",
            mutation=True,
            payload_adapter=_adapt_update_cluster_bids,
        ),
        "reset_cluster_bids": Operation(
            client="promotion",
            method="adv_v0_normquery_bids_delete",
            mutation=True,
            payload_adapter=_adapt_reset_cluster_bids,
        ),
        "start_report": Operation(
            client="analytics",
            method="api_v2_nm_report_downloads_post",
            mutation=True,
            payload_adapter=_adapt_start_report,
        ),
        "reply_feedback": Operation(
            client="communications",
            method="api_v1_feedbacks_answer_post",
            mutation=True,
            payload_adapter=_adapt_reply_feedback,
        ),
        "reply_question": Operation(
            client="communications",
            method="api_v1_questions_patch",
            mutation=True,
            payload_adapter=_adapt_reply_question,
        ),
        "send_chat_message": Operation(
            client="communications",
            method="api_v1_seller_message_post",
            mutation=True,
            payload_adapter=_adapt_send_chat_message,
        ),
        "deposit_campaign_budget": Operation(
            client="promotion",
            method="adv_v1_budget_deposit_post",
            mutation=True,
            payload_adapter=_adapt_deposit_campaign_budget,
        ),
    }
)


class CurrentPromotionApi(promotion.DefaultApi):
    """Current read-only budget endpoint missing from the pinned generated SDK."""

    def api_advert_v2_budget_post(self, advert_ids: list[int]) -> dict[str, object]:
        """Read budgets. | Персональный | 1 мин | 20 запросов | 3 сек | 4 |
        | Базовый | 1 ч | 4 запроса | 15 мин | 1 |
        """
        params = self.api_client.param_serialize(
            method="POST",
            resource_path="/api/advert/v2/budget",
            path_params={},
            query_params=[],
            header_params={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            body={"advertIds": advert_ids},
            post_params=[],
            files={},
            auth_settings=["HeaderApiKey"],
            collection_formats={},
            _host="https://advert-api.wildberries.ru",
            _request_auth=None,
        )
        return _as_result(_read_raw_json_response(self.api_client.call_api(*params)))

    def api_advert_v2_budget_single_post(
        self, advert_ids: list[int]
    ) -> dict[str, object]:
        """Read one budget. | Персональный | 1 мин | 20 запросов | 3 сек | 4 |
        | Базовый | 1 ч | 4 запроса | 15 мин | 1 |
        """
        response = self.api_advert_v2_budget_post(advert_ids)
        rows = response.get("adverts")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("advertId") == advert_ids[0]:
                currency = row.get("currency")
                if currency != "RUB":
                    return {
                        "total": None,
                        "currency": currency,
                        "reason": "WB currency is not RUB",
                    }
                if not isinstance(row.get("total"), int | float):
                    return {
                        "total": None,
                        "currency": currency,
                        "reason": "WB omitted budget.total",
                        "source": "/api/advert/v2/budget",
                    }
                return {**row, "source": "/api/advert/v2/budget"}
        return {
            "total": None,
            "reason": "WB omitted the requested campaign budget",
            "source": "/api/advert/v2/budget",
        }


def _create_sdk_clients(token: str) -> dict[str, object]:
    """Create isolated generated SDK clients without issuing a request."""

    return {
        "general": general.DefaultApi(
            general.ApiClient(general.Configuration(api_key={"HeaderApiKey": token}))
        ),
        "items": items.DefaultApi(
            items.ApiClient(items.Configuration(api_key={"HeaderApiKey": token}))
        ),
        "orders_fbs": orders_fbs.DefaultApi(
            orders_fbs.ApiClient(
                orders_fbs.Configuration(api_key={"HeaderApiKey": token})
            )
        ),
        "rates": rates.DefaultApi(
            rates.ApiClient(rates.Configuration(api_key={"HeaderApiKey": token}))
        ),
        "reports": reports.DefaultApi(
            reports.ApiClient(reports.Configuration(api_key={"HeaderApiKey": token}))
        ),
        "promotion": CurrentPromotionApi(
            promotion.ApiClient(
                promotion.Configuration(api_key={"HeaderApiKey": token})
            )
        ),
        "analytics": analytics.DefaultApi(
            analytics.ApiClient(
                analytics.Configuration(api_key={"HeaderApiKey": token})
            )
        ),
        "finances": finances.DefaultApi(
            finances.ApiClient(finances.Configuration(api_key={"HeaderApiKey": token}))
        ),
        "communications": communications.DefaultApi(
            communications.ApiClient(
                communications.Configuration(api_key={"HeaderApiKey": token})
            )
        ),
    }


def _to_json_value(value: object) -> JsonValue:
    """Recursively turn common SDK response types into JSON-compatible values."""

    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Enum):
        return _to_json_value(value.value)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, Decimal | UUID):
        return str(value)
    if isinstance(value, BaseModel):
        return _to_json_value(
            value.model_dump(mode="json", by_alias=True, exclude_none=True)
        )
    if is_dataclass(value) and not isinstance(value, type):
        return _to_json_value(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _to_json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_to_json_value(item) for item in value]
    raise TypeError(f"unsupported response type: {type(value).__name__}")


def _as_result(value: object) -> dict[str, object]:
    serialized = _to_json_value(value)
    if isinstance(serialized, dict):
        return cast(dict[str, object], serialized)
    return {"data": serialized}


class WildberriesGateway:
    """Dispatch only registry-listed operations to generated SDK clients."""

    def __init__(
        self,
        token: str,
        clients: Mapping[str, object] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._clients = (
            dict(clients) if clients is not None else _create_sdk_clients(token)
        )
        self._sleep = sleep if sleep is not None else _default_sleep
        self._scope_mask: int | None = None
        self._scope_categories: list[str] = []
        self._token_type = "personal"
        try:
            encoded = token.split(".")[1]
            claims = json.loads(
                base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            )
            mask = claims.get("s") if isinstance(claims, dict) else None
            if type(mask) is int and 0 <= mask < 2**64:
                self._scope_mask = mask
                # Official JWT bit positions: dev.wildberries.ru/docs/openapi/api-information.
                categories = {
                    1: "content",
                    2: "analytics",
                    3: "prices",
                    4: "marketplace",
                    5: "statistics",
                    6: "promotion",
                    7: "feedbacks_questions",
                    9: "buyers_chat",
                    10: "supplies",
                    11: "returns",
                    12: "documents",
                    13: "finance",
                    16: "users",
                }
                self._scope_categories = [
                    name for bit, name in categories.items() if mask & (1 << bit)
                ]
            if isinstance(claims, dict) and claims.get("acc") == 1:
                self._token_type = "basic"
        except (IndexError, ValueError, UnicodeDecodeError):
            pass
        for client in self._clients.values():
            instrument_client(client)

    def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        return self._invoke(operation, payload, mutation=False)

    def read_once(
        self, operation: str, payload: dict[str, object], timeout_sec: float
    ) -> dict[str, object]:
        """One bounded observation, without retries that could exceed a polling deadline."""
        return self._invoke(
            operation, payload, mutation=False, retry=False, timeout=timeout_sec
        )

    def write(self, operation: str, payload: dict[str, object]) -> dict[str, object]:
        return self._invoke(operation, payload, mutation=True)

    def write_once(
        self, operation: str, payload: dict[str, object], timeout_sec: float
    ) -> dict[str, object]:
        """One bounded mutation attempt; never replay a business action."""
        return self._invoke(
            operation, payload, mutation=True, retry=False, timeout=timeout_sec
        )

    def validate_write(self, operation: str, payload: dict[str, object]) -> None:
        """Validate a planned write without constructing a network request."""

        self._validated_arguments(operation, payload, mutation=True)

    def _validated_arguments(
        self,
        operation_name: str,
        payload: Mapping[str, object],
        *,
        mutation: bool,
    ) -> tuple[Operation, Mapping[str, object]]:
        operation = OPERATIONS.get(operation_name)
        if operation is None:
            raise WBError(
                operation="unknown",
                kind="unknown_operation",
                message="Unknown operation. Only named Wildberries MCP operations are available.",
                retryable=False,
            )
        if operation.mutation != mutation:
            mode = "write" if operation.mutation else "read"
            raise WBError(
                operation=operation_name,
                kind="operation_mode_mismatch",
                message=f"This operation must be called through {mode}().",
                retryable=False,
            )
        try:
            arguments = (
                operation.payload_adapter(payload)
                if operation.payload_adapter is not None
                else payload
            )
        except (TypeError, ValueError, ValidationError) as error:
            raise WBError(
                operation=operation_name,
                kind="invalid_payload",
                message="Payload is invalid for this Wildberries operation.",
                retryable=False,
            ) from error
        return operation, arguments

    def _invoke(
        self,
        operation_name: str,
        payload: Mapping[str, object],
        *,
        mutation: bool,
        retry: bool = True,
        timeout: float | None = None,
    ) -> dict[str, object]:
        operation, arguments = self._validated_arguments(
            operation_name, payload, mutation=mutation
        )

        client = self._clients.get(operation.client)
        if client is None:
            raise WBError(
                operation=operation_name,
                kind="client_unavailable",
                message="The required Wildberries SDK client is unavailable.",
                retryable=False,
            )
        method = getattr(client, operation.method, None)
        if not callable(method):
            raise WBError(
                operation=operation_name,
                kind="sdk_method_unavailable",
                message="The required Wildberries SDK method is unavailable.",
                retryable=False,
            )

        started = monotonic()
        try:
            response = self._call_with_retry(
                operation_name,
                method,
                arguments,
                mutation=mutation,
                retry=retry,
                timeout=timeout,
                raw_json=operation.raw_json,
            )
        except WBError as error:
            if (
                mutation
                and operation.client == "promotion"
                and error.kind == "wb_rejected"
            ):
                error.diagnosis = self._diagnose_ad_write(
                    operation_name,
                    payload,
                    error.diagnosis,
                    timeout_sec=10
                    if timeout is None
                    else min(10, max(0, timeout - (monotonic() - started))),
                )
            raise
        except Exception as error:
            raise self._sdk_error(operation_name, error) from None

        try:
            return _as_result(response)
        except (TypeError, ValueError) as error:
            raise WBError(
                operation=operation_name,
                kind="serialization_error",
                message="Wildberries returned a response that cannot be serialized safely.",
                retryable=False,
            ) from error

    def _diagnose_ad_write(
        self,
        operation: str,
        payload: Mapping[str, object],
        diagnosis: dict[str, object] | None,
        timeout_sec: float = 10,
    ) -> dict[str, object]:
        """Collect bounded, fresh facts after rejection; diagnostics can never repeat a write."""
        deadline = monotonic() + timeout_sec
        result = dict(diagnosis or {})
        result["observed_at"] = datetime.now().astimezone().isoformat()
        campaign_ids: set[int] = set()
        candidates = [payload]
        for key in ("campaigns", "bids"):
            rows = payload.get(key)
            if isinstance(rows, list):
                candidates.extend(row for row in rows if isinstance(row, Mapping))
        for row in candidates:
            value = row.get("campaign_id")
            if type(value) is int:
                campaign_ids.add(value)
        if not campaign_ids:
            result["unavailable"] = (
                "No existing campaign ID is available for this operation."
            )
            return result

        def observe(name: str, data: dict[str, object]) -> dict[str, object]:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise WBError(
                    operation=name,
                    kind="diagnosis_deadline",
                    message="Diagnosis deadline reached.",
                    retryable=False,
                )
            return self.read_once(name, data, timeout_sec=remaining)

        facts: list[dict[str, object]] = []
        for campaign_id in sorted(campaign_ids):
            fact: dict[str, object] = {"campaign_id": campaign_id}
            unavailable: dict[str, str] = {}
            facts.append(fact)
            try:
                response = observe("get_campaign", {"campaign_id": campaign_id})
                adverts = response.get("adverts", [])
                matched = (
                    [
                        row
                        for row in adverts
                        if isinstance(row, dict) and row.get("id") == campaign_id
                    ]
                    if isinstance(adverts, list)
                    else []
                )
                if len(matched) != 1:
                    unavailable["campaign"] = (
                        "Campaign was absent or ambiguous in fresh readback."
                    )
                    fact["unavailable"] = unavailable
                    continue
                campaign = matched[0]
                status = campaign.get("status")
                if type(status) is int:
                    fact["status"] = status
                else:
                    unavailable["status"] = "Fresh response omitted campaign status."
                settings = campaign.get("settings")
                settings = settings if isinstance(settings, dict) else {}
                placements = settings.get("placements")
                if isinstance(placements, dict) and all(
                    type(placements.get(key)) is bool
                    for key in ("search", "recommendations")
                ):
                    fact["placements"] = {
                        key: placements[key] for key in ("search", "recommendations")
                    }
                else:
                    unavailable["placements"] = (
                        "Fresh response omitted placement flags."
                    )
                if operation in {"start_campaign", "deposit_campaign_budget"}:
                    try:
                        budget = observe(
                            "campaign_budget", {"campaign_id": campaign_id}
                        )
                        values = {
                            key: value
                            for key, value in budget.items()
                            if key in {"cash", "netting", "total"}
                            and type(value) in {int, float}
                        }
                        if values:
                            fact["budget"] = values
                        else:
                            unavailable["budget"] = (
                                "Fresh response omitted numeric budget."
                            )
                    except WBError as error:
                        unavailable["budget"] = error.kind
                if operation in {"update_bids", "update_cluster_bids"}:
                    try:
                        bids = payload.get("bids", [])
                        nm_ids = (
                            sorted(
                                {
                                    row["nm_id"]
                                    for row in bids
                                    if isinstance(row, dict)
                                    and type(row.get("nm_id")) is int
                                    and row.get("campaign_id", campaign_id)
                                    == campaign_id
                                }
                            )
                            if isinstance(bids, list)
                            else []
                        )
                        payment = settings.get("payment_type")
                        if (
                            not nm_ids
                            or len(nm_ids) > 100
                            or not isinstance(payment, str)
                            or payment not in {"cpm", "cpc"}
                        ):
                            unavailable["minimum_bids"] = (
                                "Product IDs or payment type could not be established."
                            )
                        else:
                            minimum = observe(
                                "minimum_campaign_bids",
                                {
                                    "campaign_id": campaign_id,
                                    "nm_ids": nm_ids,
                                    "payment_type": payment,
                                    "placement_types": ["search", "recommendation"],
                                },
                            )
                            rows = minimum.get("bids", [])
                            minimum_rows: list[dict[str, object]] = []
                            if isinstance(rows, list):
                                for row in rows:
                                    if (
                                        not isinstance(row, dict)
                                        or row.get("nm_id") not in nm_ids
                                    ):
                                        continue
                                    entries = row.get("bids", [])
                                    if isinstance(entries, list):
                                        for entry in entries:
                                            if (
                                                isinstance(entry, dict)
                                                and type(entry.get("value")) is int
                                                and isinstance(entry.get("type"), str)
                                                and entry.get("type")
                                                in {
                                                    "search",
                                                    "recommendation",
                                                    "combined",
                                                }
                                            ):
                                                minimum_rows.append(
                                                    {
                                                        "nm_id": row["nm_id"],
                                                        "placement": entry["type"],
                                                        "value": entry["value"],
                                                        "unit": "kopecks",
                                                    }
                                                )
                            if minimum_rows:
                                fact["minimum_bids"] = minimum_rows
                            else:
                                unavailable["minimum_bids"] = (
                                    "Fresh response omitted numeric minimum bids."
                                )
                    except WBError as error:
                        unavailable["minimum_bids"] = error.kind
            except WBError as error:
                unavailable["campaign"] = error.kind
            if unavailable:
                fact["unavailable"] = unavailable
        result["campaigns"] = facts
        return result

    def _call_with_retry(
        self,
        operation_name: str,
        method: Callable[..., object],
        arguments: Mapping[str, object],
        *,
        mutation: bool,
        retry: bool = True,
        timeout: float | None = None,
        raw_json: bool = False,
    ) -> object:
        """Call an SDK method, retrying throttled reads with linear backoff.

        Writes are never retried: WB budget deposits are not idempotent, so a
        silent second attempt could double-charge the account.
        """

        attempt = 0
        while True:
            try:
                with request_policy(
                    operation_name, method, timeout=timeout, token_type=self._token_type
                ):
                    response = method(**arguments)
                    return _read_raw_json_response(response) if raw_json else response
            except Exception as error:
                wrapped = self._sdk_error(operation_name, error)
                if wrapped.kind == "token_scope":
                    wrapped.diagnosis = {
                        "scope_mask": self._scope_mask,
                        "enabled_categories": self._scope_categories,
                        "read_only": bool(self._scope_mask & (1 << 30))
                        if self._scope_mask is not None
                        else None,
                        "required_category": OPERATIONS[operation_name].client,
                        "action": "Check that the token permits the required API category.",
                    }
                if (
                    mutation
                    or not retry
                    or not wrapped.retryable
                    or attempt >= RETRY_ATTEMPTS
                    or wrapped.kind not in _RETRYABLE_KINDS
                ):
                    raise wrapped from None
                attempt += 1
                slow = (
                    wrapped.kind == "rate_limited"
                    and operation_name in _SLOW_RATE_LIMIT_OPERATIONS
                )
                base = (
                    SLOW_RATE_LIMIT_DELAY_SECONDS if slow else RETRY_BASE_DELAY_SECONDS
                )
                self._sleep(
                    max(base * attempt, retry_after(getattr(error, "headers", {})))
                )

    @staticmethod
    def _sdk_error(operation: str, error: Exception) -> WBError:
        status = getattr(error, "status", None)
        reason = getattr(error, "reason", None)
        if status == 429:
            return WBError(
                operation=operation,
                kind="rate_limited",
                message="Wildberries rate limit reached; retry later.",
                retryable=True,
                retry_after_seconds=retry_after(getattr(error, "headers", {})) or None,
            )
        if isinstance(status, int) and status >= 500:
            return WBError(
                operation=operation,
                kind="service_unavailable",
                message="Wildberries service is temporarily unavailable; retry later.",
                retryable=True,
            )
        body = str(getattr(error, "body", ""))[:16_384].lower()
        if status == 404 and "deprecated" in body:
            return WBError(
                operation=operation,
                kind="deprecated_on_wb",
                message="This method is deprecated on Wildberries; use its current replacement.",
                retryable=False,
            )
        if status == 403 and "scope is not allowed" in body:
            return WBError(
                operation=operation,
                kind="token_scope",
                message="The token does not permit this Wildberries API category.",
                retryable=False,
                diagnosis={"action": "Check token category permissions."},
            )
        if isinstance(status, int) and 400 <= status < 500:
            return WBError(
                operation=operation,
                kind="wb_rejected",
                message="Wildberries rejected this request; inspect the operation preconditions.",
                retryable=False,
                diagnosis={
                    "http_status": status,
                    "checks": [
                        "minimum_bids",
                        "placements",
                        "campaign_status",
                        "campaign_budget",
                    ],
                }
                if OPERATIONS.get(operation, Operation("", "")).client == "promotion"
                else {"http_status": status, "checks": ["payload", "resource_state"]},
            )
        if (
            status == 0
            or isinstance(error, TimeoutError | ConnectionError | Urllib3HTTPError)
            or isinstance(reason, TimeoutError | ConnectionError | Urllib3HTTPError)
        ):
            return WBError(
                operation=operation,
                kind="transport_error",
                message="Wildberries request could not be completed; retry later.",
                retryable=True,
            )
        return WBError(
            operation=operation,
            kind="response_unverified",
            message="The SDK response could not be verified; read back state before repeating a write.",
            retryable=False,
        )
