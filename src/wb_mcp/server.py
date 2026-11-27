"""Explicit FastMCP tools for the safe Wildberries seller workflows."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from importlib.metadata import version
from typing import Any, Final, Literal, Protocol, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp import types as mcp_types
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

from .audit import as_list, as_map
from .audit import audit as run_audit
from .changes import ChangePlan, ChangeStore, ConfirmationError, ConfirmationExpired
from .describe import schema_help
from .gateway import OPERATIONS, WBError, WildberriesGateway
from .shaping import aggregate_clusters, closed_date, closed_through, shape_result
from .writes import (
    STATUS_WAIT_LIMIT,
    TOOL_DEADLINE,
    WriteExecutor,
    WriteLedger,
    minus_pairs,
    redact,
    remaining_seconds,
    rows,
)


class Gateway(Protocol):
    """The small gateway surface used by public MCP tools."""

    def read(self, operation: str, payload: dict[str, object]) -> dict[str, object]: ...

    def write(
        self, operation: str, payload: dict[str, object]
    ) -> dict[str, object]: ...


class PayloadModel(BaseModel):
    """Reject accidental endpoint and transport fields in every MCP payload."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class EmptyPayload(PayloadModel):
    """Explicit empty payload for SDK operations without public parameters."""


class CardListSort(PayloadModel):
    ascending: StrictBool = Field(
        default=False,
        description="Сортировать карточки по дате изменения по возрастанию.",
        examples=[False],
    )


class CardListCursor(PayloadModel):
    limit: StrictInt = Field(
        default=10,
        ge=1,
        le=100,
        description="Размер страницы карточек, не более 100.",
        examples=[10],
    )
    updated_at: StrictStr | None = Field(
        default=None,
        alias="updatedAt",
        description="Курсор: дата изменения из предыдущего ответа ISO 8601.",
        examples=["2026-07-23T10:15:00Z"],
    )
    nm_id: StrictInt | None = Field(
        default=None,
        alias="nmID",
        description="Курсор: артикул WB из предыдущего ответа.",
        examples=[123456789],
    )


class CardListFilter(PayloadModel):
    with_photo: StrictInt | None = Field(
        default=None,
        alias="withPhoto",
        description="Фильтр фото: -1 любые, 1 с фото, 2 без фото.",
        examples=[-1],
    )
    text_search: StrictStr | None = Field(
        default=None,
        alias="textSearch",
        description="Поиск по артикулу продавца, WB или баркоду.",
        examples=["SKU-42"],
    )
    tag_ids: list[StrictInt] | None = Field(
        default=None,
        alias="tagIDs",
        description="ID ярлыков для фильтра карточек.",
        examples=[[12, 34]],
    )
    allowed_categories_only: StrictBool | None = Field(
        default=None,
        alias="allowedCategoriesOnly",
        description="Ограничить разрешёнными категориями.",
        examples=[True],
    )
    object_ids: list[StrictInt] | None = Field(
        default=None,
        alias="objectIDs",
        description="ID предметов WB для фильтра.",
        examples=[[105]],
    )
    brands: list[StrictStr] | None = Field(
        default=None,
        description="Бренды для фильтра.",
        examples=[["YIT"]],
    )
    imt_id: StrictInt | None = Field(
        default=None,
        alias="imtID",
        description="ID объединённой карточки для фильтра.",
        examples=[987654],
    )


class CardListSettings(PayloadModel):
    sort: CardListSort | None = Field(default=None, description="Порядок сортировки.")
    filter: CardListFilter | None = Field(default=None, description="Фильтры списка.")
    cursor: CardListCursor = Field(
        default_factory=CardListCursor,
        description="Курсор постраничной выдачи.",
    )


class ListCardsPayload(PayloadModel):
    settings: CardListSettings = Field(
        default_factory=CardListSettings,
        description="Настройки фильтра, сортировки и курсора карточек.",
    )
    locale: Literal["ru", "en", "zh"] | None = Field(
        default="ru",
        description="Язык названий и значений в ответе.",
        examples=["ru"],
    )


class CardSchemaPayload(PayloadModel):
    locale: Literal["ru", "en", "zh"] | None = Field(
        default="ru",
        description="Язык названий категорий и характеристик.",
        examples=["ru"],
    )
    subject_id: StrictInt | None = Field(
        default=None,
        description="ID предмета: при передаче возвращаются его характеристики.",
        examples=[105],
    )
    parent_id: StrictInt | None = Field(
        default=None,
        description="ID родительской категории для списка предметов.",
        examples=[694],
    )
    name: StrictStr | None = Field(
        default=None,
        description="Подстрока названия предмета для поиска.",
        examples=["Носки"],
    )
    limit: StrictInt | None = Field(
        default=None,
        ge=1,
        le=1000,
        description="Размер страницы предметов.",
        examples=[100],
    )
    offset: StrictInt | None = Field(
        default=None,
        ge=0,
        description="Смещение страницы предметов.",
        examples=[0],
    )

    @model_validator(mode="after")
    def subject_id_cannot_be_combined_with_subject_list_filters(
        self,
    ) -> CardSchemaPayload:
        if self.subject_id is not None and any(
            value is not None
            for value in (self.parent_id, self.name, self.limit, self.offset)
        ):
            raise ValueError("subject_id cannot be combined with category list filters")
        return self


class CardErrorsCursor(PayloadModel):
    limit: StrictInt = Field(
        default=100,
        ge=1,
        le=100,
        description="Количество пакетов ошибок, не более 100.",
        examples=[100],
    )
    updated_at: StrictStr | None = Field(
        default=None,
        alias="updatedAt",
        description="Дата курсора из предыдущего ответа.",
        examples=["2026-07-23T10:15:00Z"],
    )
    batch_uuid: StrictStr | None = Field(
        default=None,
        alias="batchUUID",
        description="ID последнего пакета ошибок из предыдущего ответа.",
        examples=["68f04a7b-a3cb-4f01-a1ce-3fd5c6cad011"],
    )


class CardErrorsOrder(PayloadModel):
    ascending: StrictBool = Field(
        default=True,
        description="Выдавать пакеты ошибок по возрастанию.",
        examples=[True],
    )


class CardErrorsPayload(PayloadModel):
    cursor: CardErrorsCursor = Field(default_factory=CardErrorsCursor)
    order: CardErrorsOrder = Field(default_factory=CardErrorsOrder)
    locale: Literal["ru", "en", "zh"] | None = Field(
        default="ru",
        description="Язык названий предметов в ошибках.",
        examples=["ru"],
    )


class PricesPayload(PayloadModel):
    limit: StrictInt = Field(
        default=100,
        ge=1,
        le=1000,
        description="Количество товаров с ценами на странице.",
        examples=[100],
    )
    offset: StrictInt = Field(
        default=0,
        ge=0,
        description="Смещение для пагинации цен.",
        examples=[0],
    )
    filter_nm_id: StrictInt | None = Field(
        default=None,
        description="Артикул WB для точечного поиска цены.",
        examples=[123456789],
    )


class StocksPayload(PayloadModel):
    warehouse_id: StrictInt = Field(
        description="ID склада продавца.",
        examples=[12345],
    )
    chrt_ids: list[StrictInt] = Field(
        min_length=1,
        max_length=1000,
        description="ID размеров товаров для запроса остатков.",
        examples=[[987654321]],
    )


class OrdersPayload(PayloadModel):
    limit: StrictInt = Field(
        default=100,
        ge=1,
        le=1000,
        description="Количество FBS заказов на странице.",
        examples=[100],
    )
    next: StrictInt = Field(
        default=0,
        ge=0,
        description="Курсор FBS-заказов; для первой страницы 0.",
        examples=[0],
    )
    date_from: StrictInt | None = Field(
        default=None,
        description="Начало периода UNIX timestamp UTC.",
        examples=[1_700_000_000],
    )
    date_to: StrictInt | None = Field(
        default=None,
        description="Конец периода UNIX timestamp UTC.",
        examples=[1_700_086_400],
    )

    @model_validator(mode="after")
    def dates_must_be_in_order(self) -> OrdersPayload:
        if (
            self.date_from is not None
            and self.date_to is not None
            and self.date_to < self.date_from
        ):
            raise ValueError("date_to must not precede date_from")
        return self


class OrderStickersPayload(PayloadModel):
    sticker_type: Literal["png", "svg", "zplv", "zplh"] = Field(
        alias="type",
        description="Формат стикеров: png, svg, zplv или zplh.",
        examples=["png"],
    )
    width: StrictInt = Field(
        ge=1,
        description="Ширина стикера в миллиметрах.",
        examples=[58],
    )
    height: StrictInt = Field(
        ge=1,
        description="Высота стикера в миллиметрах.",
        examples=[40],
    )
    order_ids: list[StrictInt] = Field(
        min_length=1,
        max_length=100,
        description="До 100 ID сборочных заданий для печати.",
        examples=[[12345678]],
    )


class SuppliesPayload(PayloadModel):
    limit: StrictInt = Field(
        default=100,
        ge=1,
        le=1000,
        description="Количество FBS поставок на странице.",
        examples=[100],
    )
    next: StrictInt = Field(
        default=0,
        ge=0,
        description="Курсор поставок; для первой страницы 0.",
        examples=[0],
    )


class SupplyIdPayload(PayloadModel):
    supply_id: StrictStr = Field(
        min_length=1,
        description="ID FBS поставки.",
        examples=["WB-GI-123456"],
    )


class SupplyBarcodePayload(SupplyIdPayload):
    sticker_type: Literal["png", "svg", "zplv", "zplh"] = Field(
        alias="type",
        description="Формат QR/стикера поставки.",
        examples=["png"],
    )


class CardSize(PayloadModel):
    chrt_id: StrictInt = Field(
        alias="chrtID",
        description="ID существующего размера товара.",
        examples=[987654321],
    )
    skus: list[StrictStr] = Field(
        min_length=1,
        description="Баркоды этого размера.",
        examples=[["2000000000012"]],
    )
    tech_size: StrictStr | None = Field(
        default=None,
        alias="techSize",
        description="Технический размер, например XL.",
        examples=["XL"],
    )
    wb_size: StrictStr | None = Field(
        default=None,
        alias="wbSize",
        description="Российский размер товара.",
        examples=["50"],
    )
    price: StrictInt | None = Field(
        default=None,
        ge=0,
        description="Цена для добавляемого размера в рублях.",
        examples=[999],
    )


class CardDimensions(PayloadModel):
    length: StrictInt | None = Field(default=None, ge=1, description="Длина, см.")
    width: StrictInt | None = Field(default=None, ge=1, description="Ширина, см.")
    height: StrictInt | None = Field(default=None, ge=1, description="Высота, см.")
    weight_brutto: StrictFloat | StrictInt | None = Field(
        default=None,
        alias="weightBrutto",
        ge=0,
        description="Вес с упаковкой, кг.",
        examples=[0.25],
    )


class CardCharacteristic(PayloadModel):
    id: StrictInt = Field(description="ID характеристики.", examples=[12])
    value: StrictStr | StrictInt | StrictFloat | list[StrictStr] = Field(
        description="Значение характеристики согласно её типу.",
        examples=[["хлопок"]],
    )


class CardUpdate(PayloadModel):
    nm_id: StrictInt = Field(
        alias="nmID", description="Артикул WB.", examples=[123456789]
    )
    vendor_code: StrictStr = Field(
        alias="vendorCode",
        min_length=1,
        description="Артикул продавца.",
        examples=["SKU-42"],
    )
    sizes: list[CardSize] = Field(
        min_length=1,
        description="Размеры и баркоды карточки, обязательные для API обновления.",
    )
    kiz_marked: StrictBool | None = Field(
        default=None,
        alias="kizMarked",
        description="Передавайте true только для явного подтверждения маркировки.",
        examples=[True],
    )
    brand: StrictStr | None = Field(
        default=None,
        description="Текущий бренд из полного снимка карточки.",
        examples=["YIT"],
    )
    title: StrictStr | None = Field(
        default=None,
        max_length=60,
        description="Итоговое название из полного снимка, максимум 60 символов.",
        examples=["Носки хлопковые"],
    )
    description: StrictStr | None = Field(
        default=None,
        description="Текущее или итоговое описание из полного снимка карточки.",
        examples=["Хлопковые носки для повседневной носки."],
    )
    dimensions: CardDimensions | None = Field(
        default=None, description="Текущие габариты с упаковкой из полного снимка."
    )
    characteristics: list[CardCharacteristic] | None = Field(
        default=None,
        description="Полный текущий набор характеристик по схеме предмета.",
    )


class UpdateCardsPayload(PayloadModel):
    cards: list[CardUpdate] = Field(
        min_length=1,
        max_length=3000,
        description=(
            "Карточки для обновления. Передайте полный текущий снимок: nmID, "
            "vendorCode, sizes, brand, title, description, dimensions и "
            "characteristics; WB очищает пропущенные поля."
        ),
    )


class SaveMediaPayload(PayloadModel):
    nm_id: StrictInt = Field(
        description="Артикул WB карточки.",
        examples=[123456789],
    )
    media_urls: list[StrictStr] = Field(
        min_length=1,
        alias="mediaUrls",
        description=(
            "Полный упорядоченный список URL изображений/видео. Он заменит все "
            "существующие медиа карточки."
        ),
        examples=[["https://cdn.example.invalid/card-1.jpg"]],
    )


class PriceItem(PayloadModel):
    nm_id: StrictInt = Field(
        alias="nmID", description="Артикул WB.", examples=[123456789]
    )
    price: StrictInt | None = Field(
        default=None,
        ge=0,
        description="Новая цена в рублях.",
        examples=[999],
    )
    discount: StrictInt | None = Field(
        default=None,
        ge=0,
        le=100,
        description="Новая скидка, проценты.",
        examples=[10],
    )

    @model_validator(mode="after")
    def price_or_discount_is_required(self) -> PriceItem:
        if self.price is None and self.discount is None:
            raise ValueError("price or discount is required")
        return self


class SetPricesPayload(PayloadModel):
    items: list[PriceItem] = Field(
        max_length=1000,
        description="До 1000 цен или скидок; пустой список возвращает no_change без подтверждения.",
        examples=[[{"nmID": 123456789, "price": 999, "discount": 10}]],
    )


class StockItem(PayloadModel):
    chrt_id: StrictInt = Field(
        alias="chrtId", description="ID размера.", examples=[987654321]
    )
    amount: StrictInt = Field(
        ge=0,
        le=100000,
        description="Новый остаток размера.",
        examples=[10],
    )


class SetStocksPayload(PayloadModel):
    warehouse_id: StrictInt = Field(description="ID склада продавца.", examples=[12345])
    stocks: list[StockItem] = Field(
        min_length=1,
        max_length=1000,
        description="Остатки по размерам для записи.",
        examples=[[{"chrtId": 987654321, "amount": 10}]],
    )


class ManageWarehousePayload(PayloadModel):
    action: Literal["create", "update", "delete"] = Field(
        description="Операция со складом: create, update или delete.",
        examples=["update"],
    )
    warehouse_id: StrictInt | None = Field(
        default=None,
        description="ID существующего склада для update/delete.",
        examples=[12345],
    )
    name: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Название склада для create/update.",
        examples=["Склад Коледино"],
    )
    office_id: StrictInt | None = Field(
        default=None,
        ge=1,
        description="ID склада WB для create/update.",
        examples=[15],
    )

    @model_validator(mode="after")
    def require_fields_for_selected_action(self) -> ManageWarehousePayload:
        if self.action == "create" and (self.name is None or self.office_id is None):
            raise ValueError("create requires name and office_id")
        if self.action == "update" and (
            self.warehouse_id is None or self.name is None or self.office_id is None
        ):
            raise ValueError("update requires warehouse_id, name and office_id")
        if self.action == "delete" and self.warehouse_id is None:
            raise ValueError("delete requires warehouse_id")
        return self


class OrderStatusesPayload(PayloadModel):
    order_ids: list[StrictInt] = Field(
        min_length=1,
        max_length=1000,
        description="ID FBS сборочных заданий для получения их текущих статусов.",
        examples=[[12345678]],
    )


class CancelOrderPayload(PayloadModel):
    order_id: StrictInt = Field(
        description="ID отменяемого FBS сборочного задания.",
        examples=[12345678],
    )


class CreateSupplyPayload(PayloadModel):
    name: StrictStr = Field(
        min_length=1,
        max_length=128,
        description="Название новой FBS поставки.",
        examples=["Поставка 2026-07-23"],
    )


class UpdateSupplyPayload(PayloadModel):
    action: Literal["attach_orders", "deliver", "delete"] = Field(
        description=(
            "Допустимое действие: attach_orders добавляет/перемещает заказы; "
            "deliver необратимо переводит поставку в доставку; delete удаляет поставку."
        ),
        examples=["attach_orders"],
    )
    supply_id: StrictStr = Field(
        min_length=1,
        description="ID FBS поставки.",
        examples=["WB-GI-123456"],
    )
    order_ids: list[StrictInt] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="ID заказов только для action=attach_orders.",
        examples=[[12345678]],
    )

    @model_validator(mode="after")
    def require_orders_only_when_attaching(self) -> UpdateSupplyPayload:
        if self.action == "attach_orders" and not self.order_ids:
            raise ValueError("attach_orders requires order_ids")
        if self.action != "attach_orders" and self.order_ids is not None:
            raise ValueError("order_ids are only valid for attach_orders")
        return self


class ApplyChangeInput(PayloadModel):
    scope: Literal["seller"] | None = None
    confirmation_id: StrictStr = Field(
        description="Одноразовый ID подтверждаемого плана.",
        examples=["f0f4b2d2-6b4b-4cc4-8df2-f8bd8416dc3a"],
    )


class ApplyChangesInput(PayloadModel):
    scope: Literal["seller"] | None = None
    confirmation_ids: list[StrictStr] = Field(
        min_length=1,
        max_length=50,
        description="Одноразовые ID планов, применяются по порядку.",
    )


class TariffsPayload(PayloadModel):
    kind: Literal["commission", "box", "pallet", "return", "acceptance"] = Field(
        default="commission",
        description="Тип тарифа: комиссия, короб, паллета, возврат или коэффициенты приёмки.",
        examples=["commission"],
    )
    locale: Literal["ru", "en", "zh"] | None = Field(
        default="ru",
        description="Язык комиссионного тарифа.",
    )
    date: StrictStr | None = Field(
        default=None,
        description="Дата YYYY-MM-DD для тарифов box/pallet/return.",
        examples=["2026-07-23"],
    )
    warehouse_ids: list[StrictInt] | None = Field(
        default=None,
        max_length=50,
        description="ID складов только для kind=acceptance.",
    )

    @model_validator(mode="after")
    def require_valid_tariff_filter(self) -> TariffsPayload:
        if self.kind in {"box", "pallet", "return"} and not self.date:
            raise ValueError("date is required for the selected tariff kind")
        if self.kind != "acceptance" and self.warehouse_ids is not None:
            raise ValueError("warehouse_ids are only valid for acceptance tariffs")
        return self


class CampaignListPayload(PayloadModel):
    campaign_ids: list[StrictInt] | None = Field(
        default=None,
        min_length=1,
        max_length=50,
        description="До 50 ID кампаний для точечной выборки.",
    )
    statuses: list[StrictInt] | None = Field(
        default=None,
        min_length=1,
        max_length=6,
        description="Фильтр статусов кампаний WB.",
    )
    payment_type: Literal["cpm", "cpc"] | None = Field(
        default=None,
        description="Фильтр типа оплаты кампаний.",
    )
    view: Literal["summary", "full"] = Field(
        default="summary",
        description=(
            "summary — id, статус, имя, тип оплаты/ставки, зоны, товары со ставками, "
            "дата создания (по умолчанию); full — полный ответ WB."
        ),
    )


class CampaignIdPayload(PayloadModel):
    campaign_id: StrictInt = Field(description="ID кампании WB.", examples=[123456])


class CampaignCountsPayload(PayloadModel):
    view: Literal["summary", "full"] = Field(
        default="summary",
        description=(
            "Объём ответа: summary — статусы с плоским списком campaign_ids "
            "(по умолчанию), full — полный ответ WB с временем изменения."
        ),
    )


class CampaignStatsPayload(PayloadModel):
    campaign_ids: list[StrictInt] = Field(
        min_length=1,
        max_length=50,
        description="До 50 ID кампаний.",
        examples=[[123456]],
    )
    date_from: date = Field(
        default_factory=lambda: closed_date() - timedelta(days=6),
        description="Начало периода статистики.",
        examples=["2026-07-01"],
    )
    date_to: date = Field(
        default_factory=closed_date,
        description="Конец периода статистики.",
        examples=["2026-07-02"],
    )
    include_today: StrictBool = Field(
        default=False,
        description="Explicit live-statistics opt-in for today; future days remain forbidden.",
    )
    view: Literal["summary", "daily", "full"] = Field(
        default="summary",
        description=(
            "Объём ответа: summary — итоги кампаний (по умолчанию), daily — дни без "
            "разбивки по платформам, full — полный ответ WB."
        ),
    )

    @model_validator(mode="after")
    def check_period(self) -> CampaignStatsPayload:
        if self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        last_closed = closed_date()
        if self.date_to > last_closed and not (
            self.include_today and self.date_to == last_closed + timedelta(days=1)
        ):
            raise ValueError(
                "Statistics must end no later than yesterday; include_today explicitly permits today only"
            )
        return self


class CampaignBidsPayload(CampaignIdPayload):
    nm_id: StrictInt = Field(description="Артикул WB в кампании.", examples=[987654321])


class MinimumCampaignBidsPayload(CampaignIdPayload):
    nm_ids: list[StrictInt] = Field(
        min_length=1,
        max_length=50,
        description="Артикулы WB, для которых нужны минимальные ставки.",
        examples=[[987654321]],
    )
    payment_type: Literal["cpm", "cpc"] = Field(
        default="cpm",
        description="Модель оплаты кампании.",
    )
    placement_types: list[Literal["search", "recommendation", "combined"]] = Field(
        min_length=1,
        max_length=3,
        description="Зоны размещения в терминологии WB minimum-bids API.",
        examples=[["search"]],
    )


class SearchClustersPayload(CampaignBidsPayload):
    """Input for normalized search clusters of one campaign product."""


class DateRangePayload(PayloadModel):
    date_from: date = Field(
        default_factory=lambda: closed_date() - timedelta(days=6),
        description="Начало периода.",
        examples=["2026-07-01"],
    )
    date_to: date = Field(
        default_factory=closed_date,
        description="Конец периода.",
        examples=["2026-07-02"],
    )

    @model_validator(mode="after")
    def check_date_range(self) -> DateRangePayload:
        if self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        if self.date_to > closed_date():
            raise ValueError("Statistics must end no later than yesterday")
        return self


class JournalDateRangePayload(DateRangePayload):
    campaign_id: StrictInt | None = None
    operation: StrictStr | None = None
    verified: StrictBool | None = None
    limit: StrictInt = Field(default=100, ge=1, le=1000)
    offset: StrictInt = Field(default=0, ge=0)
    format: Literal["full", "rollback"] = "full"
    timezone: StrictStr = "Europe/Moscow"
    date_to: date = Field(default_factory=lambda: closed_date() + timedelta(days=1))

    @model_validator(mode="after")
    def check_date_range(self) -> JournalDateRangePayload:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Unknown journal timezone") from error
        if self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        return self


class SpendHistoryPayload(DateRangePayload):
    view: Literal["summary", "full"] = Field(
        default="summary",
        description=(
            "summary — итоги по дням и по кампаниям (по умолчанию); "
            "full — все списания/пополнения WB построчно."
        ),
    )


class AuditPayload(DateRangePayload):
    campaign_ids: list[StrictInt] | None = Field(
        default=None,
        max_length=100,
        description="Необязательно: до 100 ID. По умолчанию все активные (статус 9).",
    )


class SearchClusterStatsPayload(DateRangePayload):
    items: list[CampaignBidsPayload] = Field(
        min_length=1,
        max_length=60,
        description="Пары campaign_id/nm_id, не более 60; превышение отклоняется без среза.",
    )
    view: Literal["summary", "daily"] = Field(
        default="summary",
        description="Legacy alias: daily requests raw daily statistics.",
    )
    aggregate: Literal["cluster", "none"] = "cluster"
    sort: Literal["spend", "views", "clicks", "orders", "baskets", "avg_pos"] = "spend"
    top: StrictInt = Field(default=15, ge=1, le=1000)
    min_spend: StrictFloat | StrictInt = Field(default=0, ge=0)
    since_order_only: StrictBool = Field(
        default=False,
        description="Return only clusters with at least one order in the requested period.",
    )

    @model_validator(mode="after")
    def unique_pairs(self) -> SearchClusterStatsPayload:
        pairs = [(item.campaign_id, item.nm_id) for item in self.items]
        if len(set(pairs)) != len(pairs):
            raise ValueError("Duplicate campaign/product pair")
        return self


class NmDateRangePayload(DateRangePayload):
    nm_ids: list[StrictInt] = Field(
        min_length=1,
        max_length=1000,
        description="Артикулы WB для фильтра аналитики.",
        examples=[[987654321]],
    )


class SearchQueriesPayload(NmDateRangePayload):
    limit: StrictInt = Field(default=100, ge=1, le=1000, description="Размер страницы.")
    offset: StrictInt = Field(default=0, ge=0, description="Смещение страницы.")


class StockAnalyticsPayload(NmDateRangePayload):
    stock_type: Literal["", "wb", "mp"] = Field(
        default="",
        description="Тип остатков: все, WB или продавец.",
    )


class SalesPayload(PayloadModel):
    date_from: StrictStr = Field(
        min_length=10,
        description="Дата или дата-время RFC3339, начиная с которой вернуть продажи.",
        examples=["2026-07-01T00:00:00"],
    )
    flag: Literal[0, 1] = Field(
        default=0,
        description="0 — изменения с date_from, 1 — продажи ровно за указанную дату.",
    )


class StockProductsPayload(DateRangePayload):
    view: Literal["summary", "full"] = Field(
        default="summary",
        description=(
            "Объём ответа: summary — артикул, название и торговые метрики "
            "(по умолчанию), full — полный ответ WB с фото и разбивками."
        ),
    )
    nm_ids: list[StrictInt] | None = Field(
        default=None,
        max_length=1000,
        description="Необязательный фильтр по артикулам WB.",
    )
    subject_id: StrictInt | None = Field(default=None)
    brand_name: StrictStr | None = Field(default=None)
    tag_id: StrictInt | None = Field(default=None)
    stock_type: Literal["", "wb", "mp"] = Field(default="")
    skip_deleted_nm: StrictBool = Field(default=True)
    order_field: Literal[
        "ordersCount",
        "ordersSum",
        "avgOrders",
        "buyoutCount",
        "buyoutSum",
        "buyoutPercent",
        "stockCount",
        "stockSum",
        "saleRate",
        "avgStockTurnover",
        "toClientCount",
        "fromClientCount",
        "minPrice",
        "maxPrice",
        "officeMissingTime",
        "lostOrdersCount",
        "lostOrdersSum",
        "lostBuyoutsCount",
        "lostBuyoutsSum",
    ] = Field(default="stockCount")
    order_mode: Literal["asc", "desc"] = Field(default="asc")
    availability_filters: list[
        Literal[
            "deficient",
            "actual",
            "balanced",
            "nonActual",
            "nonLiquid",
            "invalidData",
        ]
    ] = Field(default_factory=list)
    limit: StrictInt = Field(default=1000, ge=1, le=1000)
    offset: StrictInt = Field(default=0, ge=0)


class WbWarehouseStocksPayload(PayloadModel):
    nm_ids: list[StrictInt] | None = Field(default=None, max_length=1000)
    chrt_ids: list[StrictInt] | None = Field(default=None)
    limit: StrictInt = Field(default=250_000, ge=1, le=250_000)
    offset: StrictInt = Field(default=0, ge=0)


class ReportStatusPayload(PayloadModel):
    download_ids: list[StrictStr] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="UUID сформированных аналитических отчётов для точечной проверки.",
    )


class FinancialDocumentsPayload(PayloadModel):
    locale: Literal["ru", "en", "zh"] | None = Field(default="ru")
    begin_date: date | None = Field(
        default=None, description="Начало периода документов."
    )
    end_date: date | None = Field(default=None, description="Конец периода документов.")
    sort: Literal["date", "category"] | None = Field(default=None)
    order: Literal["asc", "desc"] | None = Field(default=None)
    category: StrictStr | None = Field(default=None)
    limit: StrictInt | None = Field(default=50, ge=1, le=50)
    offset: StrictInt | None = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_document_filters(self) -> FinancialDocumentsPayload:
        if (self.begin_date is None) != (self.end_date is None):
            raise ValueError("begin_date and end_date must be supplied together")
        if (self.sort is None) != (self.order is None):
            raise ValueError("sort and order must be supplied together")
        if self.begin_date and self.end_date and self.begin_date > self.end_date:
            raise ValueError("begin_date must not be after end_date")
        return self


class CommunicationListPayload(PayloadModel):
    is_answered: StrictBool = Field(
        default=False, description="Получить отвеченные или неотвеченные записи."
    )
    take: StrictInt = Field(default=100, ge=1, le=5000, description="Размер страницы.")
    skip: StrictInt = Field(default=0, ge=0, description="Смещение страницы.")
    nm_id: StrictInt | None = Field(default=None, description="Фильтр по артикулу WB.")
    order: Literal["dateAsc", "dateDesc"] | None = Field(default="dateDesc")
    date_from: StrictInt | None = Field(
        default=None, ge=0, description="Unix timestamp начала периода."
    )
    date_to: StrictInt | None = Field(
        default=None, ge=0, description="Unix timestamp конца периода."
    )

    @model_validator(mode="after")
    def check_communication_dates(self) -> CommunicationListPayload:
        if (
            self.date_from is not None
            and self.date_to is not None
            and self.date_from > self.date_to
        ):
            raise ValueError("date_from must not be after date_to")
        return self


class ChatEventsPayload(PayloadModel):
    next: StrictInt | None = Field(
        default=None,
        ge=0,
        description="Unix timestamp в миллисекундах для следующего пакета событий.",
    )


class CampaignUpdatePayload(PayloadModel):
    action: Literal["create", "start", "pause", "stop", "delete", "rename"] = Field(
        description=(
            "Действие над кампанией: создание, запуск, пауза, остановка, удаление "
            "остановленной кампании или переименование."
        ),
        examples=["pause"],
    )
    campaign_id: StrictInt | None = Field(
        default=None, description="ID существующей кампании."
    )
    name: StrictStr | None = Field(default=None, min_length=1, max_length=100)
    nm_ids: list[StrictInt] | None = Field(default=None, min_length=1, max_length=50)
    bid_type: Literal["manual", "unified"] = Field(default="manual")
    payment_type: Literal["cpm", "cpc"] = Field(default="cpm")
    placement_types: list[Literal["search", "recommendations"]] | None = Field(
        default=None,
        min_length=1,
        max_length=2,
    )

    @model_validator(mode="after")
    def check_campaign_action(self) -> CampaignUpdatePayload:
        if self.action == "create":
            if not self.name:
                raise ValueError("name is required for campaign creation")
            if self.campaign_id is not None:
                raise ValueError("campaign_id is not valid for campaign creation")
            return self
        if self.campaign_id is None:
            raise ValueError("campaign_id is required for this campaign action")
        if self.action == "rename" and not self.name:
            raise ValueError("name is required for campaign rename")
        if self.action != "rename" and any(
            value is not None
            for value in (self.name, self.nm_ids, self.placement_types)
        ):
            raise ValueError(
                "extra campaign fields are only valid for create or rename"
            )
        return self


class RubleBid(PayloadModel):
    bid_rub: StrictFloat | StrictInt = Field(
        gt=0,
        allow_inf_nan=False,
        description="Ставка в рублях, до двух знаков после запятой.",
    )

    @model_validator(mode="after")
    def check_precision(self) -> RubleBid:
        kopecks = Decimal(str(self.bid_rub)) * 100
        if kopecks != kopecks.to_integral_value():
            raise ValueError("bid_rub must have at most two decimal places")
        return self


class CampaignBid(RubleBid):
    nm_id: StrictInt = Field(description="Артикул WB.")
    placement: Literal["search", "recommendations", "combined"] = Field(
        description="Место показа ставки."
    )


class UpdateBidsPayload(CampaignIdPayload):
    bids: list[CampaignBid] = Field(
        min_length=1, max_length=100, description="Новые ставки товаров."
    )


class ClusterPair(PayloadModel):
    campaign_id: StrictInt = Field(description="ID кампании WB.", examples=[123456])
    nm_id: StrictInt = Field(description="Артикул WB в кампании.", examples=[987654321])


class ClusterPairsPayload(PayloadModel):
    items: list[ClusterPair] = Field(
        min_length=1,
        max_length=100,
        description="Пары кампания-артикул, до 100 за вызов.",
    )

    @model_validator(mode="after")
    def unique_pairs(self) -> ClusterPairsPayload:
        pairs = [(item.campaign_id, item.nm_id) for item in self.items]
        if len(set(pairs)) != len(pairs):
            raise ValueError("Duplicate campaign/product pair")
        return self


class ClusterBid(RubleBid):
    campaign_id: StrictInt = Field(description="ID кампании WB.", examples=[123456])
    nm_id: StrictInt = Field(description="Артикул WB в кампании.", examples=[987654321])
    norm_query: StrictStr = Field(
        min_length=1, description="Поисковый кластер.", examples=["кресло"]
    )


class UpdateClusterBidsPayload(PayloadModel):
    bids: list[ClusterBid] = Field(
        min_length=1,
        max_length=100,
        description="Персональные ставки кластеров, до 100 за вызов.",
    )


class CampaignPlacements(PayloadModel):
    campaign_id: StrictInt = Field(description="ID кампании WB.", examples=[123456])
    search: StrictBool = Field(description="Показывать в поиске (и каталоге).")
    recommendations: StrictBool = Field(
        description="Показывать на полках рекомендаций."
    )


class UpdatePlacementsPayload(PayloadModel):
    campaigns: list[CampaignPlacements] = Field(
        min_length=0,
        max_length=50,
        description="Кампании и их зоны показа, до 50 за вызов.",
    )


class ResetClusterBid(PayloadModel):
    campaign_id: StrictInt = Field(description="ID кампании WB.", examples=[123456])
    nm_id: StrictInt = Field(description="Артикул WB в кампании.", examples=[987654321])
    norm_query: StrictStr = Field(
        min_length=1, description="Поисковый кластер.", examples=["кресло"]
    )


class ResetClusterBidsPayload(PayloadModel):
    bids: list[ResetClusterBid] = Field(
        min_length=1,
        max_length=100,
        description="Кластеры, которым возвращается базовая ставка кампании.",
    )


class MinusPhrasesPayload(CampaignBidsPayload):
    confirm_replace: StrictBool = False
    phrases: list[StrictStr] = Field(
        max_length=1000,
        description=(
            "Фразы для добавления/удаления; при mode=replace — весь новый список "
            "(пустой очищает все)."
        ),
    )
    mode: Literal["add", "remove", "replace"] = Field(
        default="add",
        description=(
            "add (по умолчанию) — дописать к текущим; remove — убрать из текущих; "
            "replace — заменить список целиком. Для add/remove текущие минус-фразы "
            "выгружаются заново в момент применения, чужие не теряются."
        ),
    )

    @model_validator(mode="after")
    def phrases_for_merge(self) -> MinusPhrasesPayload:
        if self.mode == "replace" and not self.confirm_replace:
            raise ValueError("replace requires confirm_replace=true")
        if self.mode != "replace" and not self.phrases:
            raise ValueError("add/remove need at least one phrase")
        return self


class StartReportPayload(NmDateRangePayload):
    name: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Необязательное имя отчёта.",
    )


class FeedbackReplyPayload(PayloadModel):
    feedback_id: StrictStr = Field(min_length=1, description="ID отзыва.")
    text: StrictStr = Field(
        min_length=1, max_length=5000, description="Текст ответа на отзыв."
    )


class QuestionReplyPayload(PayloadModel):
    question_id: StrictStr = Field(min_length=1, description="ID вопроса.")
    text: StrictStr = Field(
        min_length=1, max_length=5000, description="Текст ответа на вопрос."
    )


class ChatMessagePayload(PayloadModel):
    reply_sign: StrictStr = Field(
        min_length=1,
        max_length=255,
        description="Подпись чата из списка чатов или событий.",
    )
    message: StrictStr = Field(
        min_length=1, max_length=1000, description="Текст сообщения покупателю."
    )


class CampaignBudgetDepositPayload(CampaignIdPayload):
    idempotency_key: StrictStr = Field(min_length=1, max_length=200)
    amount: StrictInt = Field(
        ge=1000,
        description="Сумма пополнения в рублях, не меньше 1000.",
        examples=[3000],
    )
    source_type: Literal[0, 1, 3] = Field(
        default=1,
        description="Источник: 0 — счёт, 1 — баланс, 3 — бонусы.",
    )


class DescribeOperationInput(PayloadModel):
    tool_name: StrictStr = Field(description="Имя публичного инструмента wb_*.")


READ_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
PLAN_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
APPLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


SERVER_VERSION = version("wb-hermes-mcp")

_VALIDATION_MESSAGE = (
    "Некорректные параметры инструмента. Проверьте структуру и обязательные поля."
)


def _validation_error() -> dict[str, object]:
    return {
        "ok": False,
        "error": {
            "kind": "validation_error",
            "message": _VALIDATION_MESSAGE,
            "retryable": False,
        },
    }


def _execution_error() -> dict[str, object]:
    return {
        "ok": False,
        "error": {
            "kind": "tool_error",
            "message": "Инструмент не удалось выполнить безопасно.",
            "retryable": False,
        },
    }


def _safe_call_result(error: dict[str, object]) -> mcp_types.CallToolResult:
    error["server_version"] = SERVER_VERSION
    error.setdefault("closed_through", closed_through())
    return mcp_types.CallToolResult(
        content=[
            mcp_types.TextContent(
                type="text",
                text=json.dumps(error, ensure_ascii=False),
            )
        ],
        structuredContent=error,
        isError=True,
    )


@dataclass(frozen=True)
class ToolInputSpec:
    allowed_root_fields: frozenset[str]
    required_root_fields: frozenset[str]
    schema: dict[str, Any]
    model: type[PayloadModel]
    payload_wrapped: bool
    payload_optional: bool


def _payload_input_schema(
    model: type[PayloadModel], *, required: bool
) -> dict[str, Any]:
    payload_schema = model.model_json_schema(by_alias=True)
    definitions = payload_schema.pop("$defs", None)
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"payload": payload_schema},
        "additionalProperties": False,
    }
    if required:
        schema["required"] = ["payload"]
    if definitions:
        schema["$defs"] = definitions
    return schema


def _strip_titles(schema: Any) -> Any:
    """Drop Pydantic's auto titles: they repeat field names in every tool list."""

    # ponytail: a property *named* "title" maps to a dict, so it survives.
    if isinstance(schema, dict):
        return {
            key: _strip_titles(value)
            for key, value in schema.items()
            if not (key == "title" and isinstance(value, str))
        }
    if isinstance(schema, list):
        return [_strip_titles(item) for item in schema]
    return schema


def _compact_result(result: Any) -> Any:
    """Re-emit tool text as compact JSON; FastMCP pretty-prints with indent=2."""

    # ponytail: ~40% fewer bytes per response; clients parse JSON, not layout.
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        text = json.dumps(result[1], ensure_ascii=False, separators=(",", ":"))
        return [mcp_types.TextContent(type="text", text=text)], result[1]
    return result


_DRY_RUN: ContextVar[bool] = ContextVar("wb_dry_run", default=False)

_ADS_READ_TOOLS = frozenset(
    {
        "wb_list_campaigns",
        "wb_get_campaign_counts",
        "wb_get_campaign_stats",
        "wb_get_campaign_spend_history",
        "wb_get_minimum_campaign_bids",
        "wb_get_campaign_budget",
        "wb_get_search_cluster_stats",
        "wb_get_search_clusters",
        "wb_get_minus_phrases",
        "wb_get_cluster_bids",
        "wb_get_adv_balance",
        "wb_portfolio_overview",
        "wb_campaign_diagnose",
        "wb_get_campaigns_budgets",
        "wb_spend_forecast",
        "wb_get_card",
        "wb_get_stocks_by_nm",
        "wb_get_warehouses",
        "wb_changes_journal",
        "wb_request_log",
        "wb_audit_campaigns",
        "wb_get_campaign_bids",
    }
)
_ADS_WRITE_TOOLS = frozenset(
    {
        "wb_plan_update_campaign",
        "wb_plan_update_bids",
        "wb_plan_update_minus_phrases",
        "wb_plan_update_placements",
        "wb_plan_update_cluster_bids",
        "wb_plan_reset_cluster_bids",
        "wb_plan_deposit_campaign_budget",
        "wb_apply_change",
        "wb_apply_changes",
        "wb_describe_operation",
        "wb_get_campaign",
        "wb_get_budget_deposits",
    }
)


_SELLER_TOOLS = frozenset(
    {
        "wb_apply_change",
        "wb_apply_changes",
        "wb_changes_journal",
        "wb_describe_operation",
        "wb_get_balance",
        "wb_get_card",
        "wb_get_card_schema",
        "wb_get_order_statuses",
        "wb_get_order_stickers",
        "wb_get_report_status",
        "wb_get_sales_funnel",
        "wb_get_search_queries",
        "wb_get_seller_profile",
        "wb_get_stock_analytics",
        "wb_get_stock_products",
        "wb_get_stocks",
        "wb_get_stocks_by_nm",
        "wb_get_supply",
        "wb_get_supply_barcode",
        "wb_get_tariffs",
        "wb_get_warehouses",
        "wb_get_wb_warehouse_stocks",
        "wb_list_card_errors",
        "wb_list_cards",
        "wb_list_chat_events",
        "wb_list_chats",
        "wb_list_feedbacks",
        "wb_list_financial_documents",
        "wb_list_new_orders",
        "wb_list_orders",
        "wb_list_prices",
        "wb_list_questions",
        "wb_list_sales",
        "wb_list_supplies",
        "wb_list_tags",
        "wb_list_warehouses",
        "wb_plan_cancel_order",
        "wb_plan_create_supply",
        "wb_plan_manage_warehouse",
        "wb_plan_reply_feedback",
        "wb_plan_reply_question",
        "wb_plan_save_media",
        "wb_plan_send_chat_message",
        "wb_plan_set_prices",
        "wb_plan_set_stocks",
        "wb_plan_start_report",
        "wb_plan_update_cards",
        "wb_plan_update_supply",
        "wb_request_log",
    }
)
_SELLER_WRITES = frozenset(
    name
    for name, operation in OPERATIONS.items()
    if operation.mutation
    and operation.client in {"items", "orders_fbs", "analytics", "communications"}
)


def _profile_includes(profile: str, name: str) -> bool:
    if profile == "full":
        return True
    if profile in {"ads_read", "ads"}:
        return name in _ADS_READ_TOOLS or (
            profile == "ads" and name in _ADS_WRITE_TOOLS
        )
    common = {
        "wb_describe_operation",
        "wb_apply_change",
        "wb_apply_changes",
        "wb_request_log",
        "wb_changes_journal",
    }
    if name in common:
        return True
    if profile == "cards":
        return any(
            part in name
            for part in ("card", "media", "price", "stock", "warehouse", "tag")
        )
    return name in {
        "wb_get_balance",
        "wb_list_financial_documents",
        "wb_list_sales",
        "wb_get_budget_deposits",
        "wb_get_adv_balance",
    }


class ReadOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    detail: Literal["compact", "summary", "full"] = "compact"
    max_bytes: int = Field(default=20000, ge=1024)


class SafeFastMCP(FastMCP):
    """FastMCP with an explicit raw-input boundary before Pydantic dispatch."""

    def __init__(self, name: str) -> None:
        self._input_specs: dict[str, ToolInputSpec] = {}
        self._read_tools: set[str] = set()
        self.seller_only = os.getenv("WB_MCP_SCOPE") == "seller"
        self._profile = os.getenv("WB_MCP_TOOLSET", "ads_read")
        if self._profile not in {"ads_read", "ads", "cards", "finance", "full"}:
            raise ValueError("Unknown WB_MCP_TOOLSET profile")
        super().__init__(name)
        self._mcp_server.version = SERVER_VERSION

    def _includes(self, name: str) -> bool:
        return _profile_includes(self._profile, name) and (
            not self.seller_only or name in _SELLER_TOOLS
        )

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        name = kwargs.get("name", "")
        if not self._includes(name):
            return lambda function: function
        annotations = kwargs.get("annotations")
        if annotations is not None and annotations.readOnlyHint:
            self._read_tools.add(name)
        return super().tool(*args, **kwargs)

    def _public_schema(self, name: str, schema: dict[str, Any]) -> dict[str, Any]:
        schema = json.loads(json.dumps(schema))
        fields: dict[str, Any] = {}
        if name in self._read_tools:
            fields = ReadOptions.model_json_schema()["properties"]
        elif name.startswith("wb_plan_"):
            fields = {"dry_run": {"type": "boolean", "default": False}}
        schema.setdefault("properties", {}).update(fields)
        payload = schema["properties"].get("payload")
        if isinstance(payload, dict):
            payload.setdefault("properties", {}).update(fields)
        return _strip_titles(schema)

    def register_payload_input(
        self,
        name: str,
        model: type[PayloadModel],
        *,
        required: bool,
    ) -> None:
        self._input_specs[name] = ToolInputSpec(
            allowed_root_fields=frozenset({"payload"}),
            required_root_fields=frozenset({"payload"}) if required else frozenset(),
            schema=_payload_input_schema(model, required=required),
            model=model,
            payload_wrapped=True,
            payload_optional=not required,
        )

    def register_root_input(self, name: str, model: type[PayloadModel]) -> None:
        schema = model.model_json_schema(by_alias=True)
        self._input_specs[name] = ToolInputSpec(
            allowed_root_fields=frozenset(model.model_fields),
            required_root_fields=frozenset(
                field_name
                for field_name, field in model.model_fields.items()
                if field.is_required()
            ),
            schema=schema,
            model=model,
            payload_wrapped=False,
            payload_optional=False,
        )

    async def list_tools(self) -> list[mcp_types.Tool]:
        tools = await super().list_tools()
        return [
            tool.model_copy(
                update={
                    "inputSchema": self._public_schema(
                        tool.name,
                        self._input_specs[tool.name].schema
                        if tool.name in self._input_specs
                        else tool.inputSchema,
                    )
                }
            )
            for tool in tools
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if not self._includes(name):
            return _safe_call_result(_validation_error())
        arguments = dict(arguments)
        spec = self._input_specs.get(name)
        options: dict[str, Any] = {}
        option_names = (
            ("detail", "max_bytes")
            if name in self._read_tools
            else (("dry_run",) if name.startswith("wb_plan_") else ())
        )
        payload = arguments.get("payload")
        if isinstance(payload, dict):
            payload = dict(payload)
            arguments["payload"] = payload
        for key in option_names:
            if key in arguments:
                options[key] = arguments.pop(key)
            if isinstance(payload, dict) and key in payload:
                value = payload.pop(key)
                if key in options and value != options[key]:
                    return _safe_call_result(_validation_error())
                options[key] = value
        if (
            "detail" not in options
            and isinstance(payload, dict)
            and payload.get("view") in {"full", "daily"}
        ):
            options["detail"] = "full"
        if name in {
            "wb_get_search_cluster_stats",
            "wb_get_minus_phrases",
            "wb_get_cluster_bids",
        } and isinstance(payload, dict):
            pairs = payload.get("items")
            if isinstance(pairs, list) and len(pairs) > 60:
                return _safe_call_result(
                    {
                        "ok": False,
                        "error": {
                            "kind": "limit_exceeded",
                            "message": "At most 60 campaign/product pairs are allowed; split the request.",
                            "limit": 60,
                            "received": len(pairs),
                            "retryable": False,
                        },
                    }
                )
        try:
            read_options = (
                ReadOptions.model_validate(options)
                if name in self._read_tools
                else ReadOptions()
            )
            if "dry_run" in options and type(options["dry_run"]) is not bool:
                return _safe_call_result(_validation_error())
        except ValidationError:
            return _safe_call_result(_validation_error())
        if spec is not None and (
            any(key not in spec.allowed_root_fields for key in arguments)
            or any(key not in arguments for key in spec.required_root_fields)
        ):
            return _safe_call_result(_validation_error())
        # Legacy explicit views remain supported; detail=full requests raw WB data.
        if (
            name in self._read_tools
            and spec is not None
            and "view" in spec.model.model_fields
        ):
            if payload is None and spec.payload_optional:
                payload = {}
                arguments["payload"] = payload
            if isinstance(payload, dict) and "view" not in payload:
                if read_options.detail == "full":
                    payload["view"] = (
                        "daily" if name == "wb_get_search_cluster_stats" else "full"
                    )
                elif name == "wb_get_campaign_stats":
                    payload["view"] = "summary"
        if spec is not None and not self._valid_input(spec, arguments):
            return _safe_call_result(_validation_error())
        dry_token = _DRY_RUN.set(options.get("dry_run", False))
        deadline_token = TOOL_DEADLINE.set(
            time.monotonic() + 50
            if name in {"wb_apply_change", "wb_apply_changes"}
            else None
        )
        try:
            from .transport import tool_context

            with tool_context(name, read_options.detail):
                result = await super().call_tool(name, arguments)
            if (
                isinstance(result, tuple)
                and len(result) == 2
                and isinstance(result[1], dict)
            ):
                raw = result[1]
                raw["server_version"] = SERVER_VERSION
                raw.setdefault("closed_through", closed_through())
                if name in self._read_tools:
                    raw = shape_result(
                        name,
                        raw,
                        "full"
                        if name == "wb_describe_operation"
                        else read_options.detail,
                        read_options.max_bytes,
                    )
                return _compact_result((result[0], raw))
            return _compact_result(result)
        except Exception:  # noqa: BLE001 - MCP boundary must not echo secrets from SDK errors.
            return _safe_call_result(_execution_error())
        finally:
            _DRY_RUN.reset(dry_token)
            TOOL_DEADLINE.reset(deadline_token)

    @staticmethod
    def _valid_input(spec: ToolInputSpec, arguments: Mapping[str, object]) -> bool:
        try:
            if spec.payload_wrapped:
                payload = arguments.get("payload")
                if payload is None:
                    if not spec.payload_optional:
                        return False
                    spec.model()
                elif isinstance(payload, Mapping):
                    spec.model.model_validate(dict(payload))
                else:
                    return False
            else:
                spec.model.model_validate(dict(arguments))
        except ValidationError:
            return False
        return True


def _parse_payload(
    raw_payload: object,
    model: type[PayloadModel],
    *,
    optional: bool,
) -> PayloadModel | None:
    if raw_payload is None:
        return model() if optional else None
    if not isinstance(raw_payload, Mapping):
        return None
    try:
        return model.model_validate(dict(raw_payload))
    except ValidationError:
        return None


_SUMMARY_TARGET_FIELDS = (
    "nm_id",
    "nmID",
    "warehouse_id",
    "order_id",
    "supply_id",
    "campaign_id",
)
_SUMMARY_SCALAR_FIELDS = frozenset(
    {
        "action",
        "amount",
        "bid_type",
        "date_from",
        "date_to",
        "office_id",
        "payment_type",
        "stock_type",
        "type",
    }
)
_SUMMARY_ID_LIST_FIELDS = frozenset(
    {"campaign_ids", "chrt_ids", "nm_ids", "order_ids", "warehouse_ids"}
)
_SUMMARY_OBJECT_LIST_FIELDS: dict[str, tuple[str, ...]] = {
    "bids": (
        "campaign_id",
        "nm_id",
        "bid_rub",
        "bid_kopecks",
        "bid",
        "placement",
        "norm_query",
    ),
    "cards": ("nmID",),
    "items": ("nmID", "price", "discount"),
    "stocks": ("chrtId", "amount"),
}
_SUMMARY_COUNT_FIELDS = {
    "mediaUrls": "media_urls_count",
    "media_urls": "media_urls_count",
    "phrases": "phrases_count",
    "placement_types": "placement_types_count",
}
_SUMMARY_TEXT_FIELDS = frozenset({"message", "name", "text"})
_SUMMARY_MAX_ITEMS = 20


def _safe_summary_scalar(value: object) -> object | None:
    if isinstance(value, date):
        return value.isoformat()
    if type(value) in (bool, int, float):
        return value
    if isinstance(value, str) and value in {
        "combined",
        "cpc",
        "cpm",
        "create",
        "delete",
        "deliver",
        "manual",
        "pause",
        "recommendations",
        "rename",
        "search",
        "start",
        "stop",
        "unified",
    }:
        return value
    return None


def _safe_summary_items(
    value: object, fields: tuple[str, ...]
) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        safe_item = {
            field: safe_value
            for field in fields
            if (safe_value := _safe_summary_scalar(item.get(field))) is not None
        }
        if safe_item:
            result.append(safe_item)
    return result


def _safe_plan_payload(payload: Mapping[str, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in payload.items():
        if key in _SUMMARY_TARGET_FIELDS:
            continue
        if key in _SUMMARY_SCALAR_FIELDS:
            safe_value = _safe_summary_scalar(value)
            if safe_value is not None:
                result[key] = safe_value
            continue
        if key in _SUMMARY_ID_LIST_FIELDS:
            if isinstance(value, list) and all(type(item) is int for item in value):
                result[key] = value
                if len(value) > _SUMMARY_MAX_ITEMS:
                    result[f"{key}_count"] = len(value)
            continue
        if key in _SUMMARY_OBJECT_LIST_FIELDS:
            if isinstance(value, list):
                result[f"{key}_count"] = len(value)
                safe_items = _safe_summary_items(
                    value, _SUMMARY_OBJECT_LIST_FIELDS[key]
                )
                if safe_items:
                    result[key] = safe_items
            continue
        if key in _SUMMARY_COUNT_FIELDS:
            if isinstance(value, list):
                result[_SUMMARY_COUNT_FIELDS[key]] = len(value)
            continue
        if key in _SUMMARY_TEXT_FIELDS and isinstance(value, str):
            result[f"{key}_length"] = len(value)
    return result


def _safe_summary_target(key: str, value: object) -> dict[str, object] | None:
    if type(value) is int:
        return {key: value}
    if key == "supply_id" and isinstance(value, str) and value.startswith("WB-"):
        return {key: value}
    return None


def _plan_summary(operation: str, payload: Mapping[str, object]) -> dict[str, object]:
    targets = [
        target
        for key in _SUMMARY_TARGET_FIELDS
        if key in payload
        if (target := _safe_summary_target(key, payload[key])) is not None
    ]
    summary: dict[str, object] = {"operation": operation}
    if targets:
        summary["targets"] = targets
    # The placements schema contains only validated IDs and switches.
    safe_payload = (
        dict(payload)
        if operation == "update_placements"
        else _safe_plan_payload(payload)
    )
    if safe_payload:
        summary["payload"] = safe_payload
    return summary


def _as_payload(model: BaseModel) -> dict[str, object]:
    return cast(
        dict[str, object],
        model.model_dump(mode="python", by_alias=True, exclude_none=True),
    )


def _gateway_error(error: WBError) -> dict[str, object]:
    return {"ok": False, "error": error.as_dict()}


def _confirmation_error(error: ConfirmationError) -> dict[str, object]:
    return {
        "ok": False,
        "expired": isinstance(error, ConfirmationExpired),
        "hint": "создай заново"
        if isinstance(error, ConfirmationExpired)
        else str(error),
        "error": {
            "kind": "confirmation_error",
            "expired": isinstance(error, ConfirmationExpired),
            "message": str(error),
            "retryable": False,
        },
    }


MINUS_PHRASES_LIMIT: Final = 1000


def _normalize_phrases(phrases: object) -> list[str]:
    """WB stores normalized queries lower-case; dedupe while keeping order."""

    seen: dict[str, None] = {}
    for phrase in as_list(phrases):
        text = " ".join(str(phrase).split()).lower()
        if text:
            seen.setdefault(text, None)
    return list(seen)


def _merge_phrases(existing: list[str], requested: list[str], mode: str) -> list[str]:
    if mode == "add":
        return existing + [q for q in requested if q not in existing]
    return [q for q in existing if q not in requested]


def _plan_result(plan: ChangePlan) -> dict[str, object]:
    return {
        "ok": True,
        "status": "planned",
        "confirmation_id": plan.confirmation_id,
        "operation": plan.operation,
        "summary": _plan_summary(plan.operation, plan.payload),
        "expires_at": plan.expires_at.isoformat(),
        "message": "Изменение не выполнено. Подтвердите его инструментом wb_apply_change.",
    }


_PUBLIC_OPERATION_HELP: dict[str, dict[str, object]] = {
    "wb_get_seller_profile": {
        "description": "Возвращает профиль текущего продавца WB.",
        "required_payload_keys": [],
        "example": {},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_tariffs": {
        "description": "Возвращает выбранный тариф или коэффициенты приёмки WB.",
        "required_payload_keys": [],
        "example": {"payload": {"kind": "commission"}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_list_campaigns": {
        "description": "Возвращает кампании продвижения с необязательными фильтрами.",
        "required_payload_keys": [],
        "example": {"payload": {"statuses": [9]}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_campaign_counts": {
        "description": (
            "Возвращает кампании, сгруппированные WB по статусу и типу. "
            "payload.view: summary (по умолчанию, плоский список campaign_ids) "
            "или full (полный ответ WB с changeTime)."
        ),
        "required_payload_keys": [],
        "example": {},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_campaign": {
        "description": "Возвращает данные одной кампании по её ID.",
        "required_payload_keys": ["campaign_id"],
        "example": {"payload": {"campaign_id": 123456}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_campaign_stats": {
        "description": "Возвращает статистику кампаний за указанный период.",
        "required_payload_keys": ["campaign_ids", "date_from", "date_to"],
        "example": {
            "payload": {
                "campaign_ids": [123456],
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_campaign_bids": {
        "description": "Возвращает рекомендуемые ставки товара в кампании.",
        "required_payload_keys": ["campaign_id", "nm_id"],
        "example": {"payload": {"campaign_id": 123456, "nm_id": 987654321}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_minimum_campaign_bids": {
        "description": "Возвращает минимальные ставки товаров по зонам размещения.",
        "required_payload_keys": [
            "campaign_id",
            "nm_ids",
            "placement_types",
        ],
        "example": {
            "payload": {
                "campaign_id": 123456,
                "nm_ids": [987654321],
                "payment_type": "cpm",
                "placement_types": ["search"],
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_campaign_budget": {
        "description": "Возвращает текущий бюджет кампании.",
        "required_payload_keys": ["campaign_id"],
        "example": {"payload": {"campaign_id": 123456}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_campaign_spend_history": {
        "description": "Возвращает историю списаний и пополнений рекламного бюджета.",
        "required_payload_keys": ["date_from", "date_to"],
        "example": {
            "payload": {
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_search_cluster_stats": {
        "description": "Дневная статистика поисковых кластеров, CPM/CPC, только чтение.",
        "required_payload_keys": ["date_from", "date_to", "items"],
        "example": {
            "payload": {
                "date_from": "2026-09-21",
                "date_to": "2026-09-22",
                "items": [{"campaign_id": 123456, "nm_id": 987654321}],
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_search_clusters": {
        "description": "Возвращает нормализованные поисковые кластеры товара в кампании.",
        "required_payload_keys": ["campaign_id", "nm_id"],
        "example": {"payload": {"campaign_id": 123456, "nm_id": 987654321}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_minus_phrases": {
        "description": (
            "Возвращает текущие минус-фразы. Обязательно вызвать перед "
            "wb_plan_update_minus_phrases: запись заменяет список целиком."
        ),
        "required_payload_keys": ["items"],
        "example": {
            "payload": {"items": [{"campaign_id": 123456, "nm_id": 987654321}]}
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_cluster_bids": {
        "description": "Возвращает персональные ставки кластеров кампании.",
        "required_payload_keys": ["items"],
        "example": {
            "payload": {"items": [{"campaign_id": 123456, "nm_id": 987654321}]}
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_adv_balance": {
        "description": (
            "Возвращает рекламный баланс: счёт, баланс и бонусы. "
            "Это не финансовый баланс продавца из wb_get_balance."
        ),
        "required_payload_keys": [],
        "example": {"payload": {}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_budget_deposits": {
        "description": "Возвращает историю пополнений рекламных бюджетов за период до 31 дня.",
        "required_payload_keys": ["date_from", "date_to"],
        "example": {"payload": {"date_from": "2026-07-01", "date_to": "2026-07-02"}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_audit_campaigns": {
        "description": (
            "Аудит активных РК за период: какой канал (поиск / реки+каталог) "
            "оставить, кластеры-кандидаты в минус, слабые кампании. Только чтение."
        ),
        "required_payload_keys": ["date_from", "date_to"],
        "example": {"payload": {"date_from": "2026-09-18", "date_to": "2026-09-24"}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_plan_update_placements": {
        "description": (
            "Планирует включение/выключение зон показа (поиск, рекомендации) у "
            "CPM-кампаний с ручной ставкой. Хотя бы одна зона должна остаться."
        ),
        "required_payload_keys": ["campaigns"],
        "example": {
            "payload": {
                "campaigns": [
                    {"campaign_id": 123456, "search": False, "recommendations": True}
                ]
            }
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_update_cluster_bids": {
        "description": (
            "Планирует персональные ставки кластеров. Ставка в РУБЛЯХ за 1000 показов, "
            "не в копейках. Работает только на CPM-кампаниях с раздельными зонами."
        ),
        "required_payload_keys": ["bids"],
        "example": {
            "payload": {
                "bids": [
                    {
                        "campaign_id": 123456,
                        "nm_id": 987654321,
                        "norm_query": "кресло",
                        "bid_rub": 490,
                    }
                ]
            }
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_reset_cluster_bids": {
        "description": "Планирует возврат кластеров на базовую ставку кампании.",
        "required_payload_keys": ["bids"],
        "example": {
            "payload": {
                "bids": [
                    {"campaign_id": 123456, "nm_id": 987654321, "norm_query": "кресло"}
                ]
            }
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_get_sales_funnel": {
        "description": "Возвращает воронку продаж по выбранным товарам и датам.",
        "required_payload_keys": ["nm_ids", "date_from", "date_to"],
        "example": {
            "payload": {
                "nm_ids": [987654321],
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_list_sales": {
        "description": "Возвращает продажи и возвраты продавца начиная с даты-времени.",
        "required_payload_keys": ["date_from"],
        "example": {"payload": {"date_from": "2026-07-01T00:00:00", "flag": 0}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_search_queries": {
        "description": "Возвращает поисковую аналитику товаров за период.",
        "required_payload_keys": ["nm_ids", "date_from", "date_to"],
        "example": {
            "payload": {
                "nm_ids": [987654321],
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_stock_analytics": {
        "description": "Возвращает аналитику остатков товаров за период.",
        "required_payload_keys": ["nm_ids", "date_from", "date_to"],
        "example": {
            "payload": {
                "nm_ids": [987654321],
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_stock_products": {
        "description": "Возвращает постраничный товарный отчёт об остатках за период.",
        "required_payload_keys": ["date_from", "date_to"],
        "example": {
            "payload": {
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
                "limit": 1000,
                "offset": 0,
            }
        },
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_wb_warehouse_stocks": {
        "description": "Возвращает текущие остатки по товарам, размерам и складам WB.",
        "required_payload_keys": [],
        "example": {"payload": {"limit": 250000, "offset": 0}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_report_status": {
        "description": "Возвращает статусы сформированных аналитических отчётов.",
        "required_payload_keys": [],
        "example": {},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_get_balance": {
        "description": "Возвращает баланс финансового аккаунта продавца.",
        "required_payload_keys": [],
        "example": {},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_list_financial_documents": {
        "description": "Возвращает финансовые документы с фильтрами периода и категории.",
        "required_payload_keys": [],
        "example": {"payload": {"limit": 50, "offset": 0}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_list_feedbacks": {
        "description": "Возвращает отзывы покупателей с фильтром по обработанности.",
        "required_payload_keys": [],
        "example": {"payload": {"is_answered": False, "take": 100, "skip": 0}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_list_questions": {
        "description": "Возвращает вопросы покупателей с фильтром по обработанности.",
        "required_payload_keys": [],
        "example": {"payload": {"is_answered": False, "take": 100, "skip": 0}},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_list_chats": {
        "description": "Возвращает доступные чаты с покупателями.",
        "required_payload_keys": [],
        "example": {},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_list_chat_events": {
        "description": "Возвращает новые события чатов с покупателями.",
        "required_payload_keys": [],
        "example": {},
        "mutation": False,
        "plan_then_apply": False,
    },
    "wb_plan_update_campaign": {
        "description": (
            "Создаёт план создания, запуска, паузы, остановки, удаления "
            "или переименования кампании."
        ),
        "required_payload_keys": ["action"],
        "example": {"payload": {"action": "pause", "campaign_id": 123456}},
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_update_bids": {
        "description": "Создаёт план изменения ставок кампании в копейках.",
        "required_payload_keys": ["campaign_id", "bids"],
        "example": {
            "payload": {
                "campaign_id": 123456,
                "bids": [{"nm_id": 987654321, "bid_rub": 100, "placement": "search"}],
            }
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_update_minus_phrases": {
        "description": (
            "Создаёт план полной установки минус-фраз товара в кампании; "
            "пустой список очищает их все."
        ),
        "required_payload_keys": ["campaign_id", "nm_id", "phrases"],
        "example": {
            "payload": {
                "campaign_id": 123456,
                "nm_id": 987654321,
                "phrases": ["нецелевой запрос"],
            }
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_start_report": {
        "description": "Создаёт план запуска выгрузки отчёта воронки продаж.",
        "required_payload_keys": ["nm_ids", "date_from", "date_to"],
        "example": {
            "payload": {
                "nm_ids": [987654321],
                "date_from": "2026-07-01",
                "date_to": "2026-07-02",
            }
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_reply_feedback": {
        "description": "Создаёт план отправки ответа на отзыв покупателя.",
        "required_payload_keys": ["feedback_id", "text"],
        "example": {
            "payload": {"feedback_id": "feedback-id", "text": "Спасибо за отзыв"}
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_reply_question": {
        "description": "Создаёт план ответа на вопрос покупателя.",
        "required_payload_keys": ["question_id", "text"],
        "example": {
            "payload": {"question_id": "question-id", "text": "Да, есть в наличии"}
        },
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_send_chat_message": {
        "description": "Создаёт план отправки текстового сообщения покупателю в чат.",
        "required_payload_keys": ["reply_sign", "message"],
        "example": {"payload": {"reply_sign": "chat-sign", "message": "Здравствуйте"}},
        "mutation": True,
        "plan_then_apply": True,
    },
    "wb_plan_deposit_campaign_budget": {
        "description": "Создаёт план пополнения бюджета кампании в рублях.",
        "required_payload_keys": ["campaign_id", "amount"],
        "example": {
            "payload": {
                "campaign_id": 123456,
                "amount": 3000,
                "source_type": 1,
            }
        },
        "mutation": True,
        "plan_then_apply": True,
    },
}


def _public_help(
    description: str,
    required_payload_keys: list[str],
    example: dict[str, object],
    *,
    mutation: bool = False,
) -> dict[str, object]:
    return {
        "description": description,
        "required_payload_keys": required_payload_keys,
        "example": example,
        "mutation": mutation,
        "plan_then_apply": mutation,
    }


_PUBLIC_OPERATION_HELP.update(
    {
        "wb_list_cards": _public_help(
            "Возвращает постраничный список карточек товара.",
            [],
            {"payload": {"settings": {"cursor": {"limit": 10}}}},
        ),
        "wb_get_card_schema": _public_help(
            "Возвращает категории, предметы или характеристики карточек.",
            [],
            {"payload": {"subject_id": 105}},
        ),
        "wb_list_card_errors": _public_help(
            "Возвращает постраничные ошибки карточек.",
            [],
            {"payload": {"cursor": {"limit": 100}}},
        ),
        "wb_list_tags": _public_help("Возвращает ярлыки карточек продавца.", [], {}),
        "wb_list_prices": _public_help(
            "Возвращает цены и скидки товаров.",
            [],
            {"payload": {"limit": 100, "offset": 0}},
        ),
        "wb_get_stocks": _public_help(
            "Возвращает остатки выбранных размеров на складе продавца.",
            ["warehouse_id", "chrt_ids"],
            {"payload": {"warehouse_id": 12345, "chrt_ids": [123456]}},
        ),
        "wb_list_warehouses": _public_help("Возвращает склады продавца.", [], {}),
        "wb_list_orders": _public_help(
            "Возвращает постраничные FBS-заказы.",
            [],
            {"payload": {"limit": 100, "next": 0}},
        ),
        "wb_list_new_orders": _public_help(
            "Возвращает список новых FBS-заказов.", [], {}
        ),
        "wb_get_order_statuses": _public_help(
            "Возвращает текущие статусы FBS-заказов.",
            ["order_ids"],
            {"payload": {"order_ids": [12345678]}},
        ),
        "wb_get_order_stickers": _public_help(
            "Генерирует стикеры FBS-заказов.",
            ["type", "width", "height", "order_ids"],
            {
                "payload": {
                    "type": "png",
                    "width": 58,
                    "height": 40,
                    "order_ids": [12345678],
                }
            },
        ),
        "wb_list_supplies": _public_help(
            "Возвращает постраничные FBS-поставки.",
            [],
            {"payload": {"limit": 100, "next": 0}},
        ),
        "wb_get_supply": _public_help(
            "Возвращает одну FBS-поставку.",
            ["supply_id"],
            {"payload": {"supply_id": "WB-GI-123456"}},
        ),
        "wb_get_supply_barcode": _public_help(
            "Возвращает стикер FBS-поставки.",
            ["supply_id", "type"],
            {"payload": {"supply_id": "WB-GI-123456", "type": "png"}},
        ),
        "wb_plan_update_cards": _public_help(
            "Создаёт план обновления карточек только из полного текущего снимка.",
            ["cards"],
            {
                "payload": {
                    "cards": [
                        {
                            "nmID": 987654321,
                            "vendorCode": "SKU-42",
                            "sizes": [{"chrtID": 1, "skus": ["123"]}],
                            "brand": "YIT",
                            "title": "Товар",
                            "description": "Описание товара",
                            "dimensions": {
                                "length": 10,
                                "width": 10,
                                "height": 10,
                                "weightBrutto": 1,
                            },
                            "characteristics": [{"id": 1, "value": "значение"}],
                        }
                    ]
                }
            },
            mutation=True,
        ),
        "wb_plan_save_media": _public_help(
            "Создаёт план полной замены медиа карточки.",
            ["nm_id", "media_urls"],
            {
                "payload": {
                    "nm_id": 987654321,
                    "media_urls": ["https://example.invalid/image.jpg"],
                }
            },
            mutation=True,
        ),
        "wb_plan_set_prices": _public_help(
            "Создаёт план изменения цен и скидок.",
            ["items"],
            {"payload": {"items": [{"nmID": 987654321, "price": 999, "discount": 10}]}},
            mutation=True,
        ),
        "wb_plan_set_stocks": _public_help(
            "Создаёт план записи остатков на складе.",
            ["warehouse_id", "stocks"],
            {
                "payload": {
                    "warehouse_id": 12345,
                    "stocks": [{"chrtId": 123456, "amount": 10}],
                }
            },
            mutation=True,
        ),
        "wb_plan_manage_warehouse": _public_help(
            "Создаёт план создания, изменения или удаления склада.",
            ["action"],
            {"payload": {"action": "create", "name": "Основной", "office_id": 12345}},
            mutation=True,
        ),
        "wb_plan_cancel_order": _public_help(
            "Создаёт план отмены FBS-заказа.",
            ["order_id"],
            {"payload": {"order_id": 12345678}},
            mutation=True,
        ),
        "wb_plan_create_supply": _public_help(
            "Создаёт план создания FBS-поставки.",
            ["name"],
            {"payload": {"name": "Поставка 2026-07-23"}},
            mutation=True,
        ),
        "wb_plan_update_supply": _public_help(
            "Создаёт план добавления заказов, сдачи или удаления FBS-поставки.",
            ["action", "supply_id"],
            {
                "payload": {
                    "action": "attach_orders",
                    "supply_id": "WB-GI-123456",
                    "order_ids": [12345678],
                }
            },
            mutation=True,
        ),
        "wb_apply_change": _public_help(
            "Однократно применяет подтверждённый ранее план.",
            ["confirmation_id"],
            {"confirmation_id": "confirmation-id"},
            mutation=True,
        ),
        "wb_apply_changes": _public_help(
            "Применяет несколько подтверждённых планов за один вызов.",
            ["confirmation_ids"],
            {"confirmation_ids": ["confirmation-id-1", "confirmation-id-2"]},
            mutation=True,
        ),
        "wb_describe_operation": _public_help(
            "Возвращает публичную справку об инструменте.",
            ["tool_name"],
            {"tool_name": "wb_list_cards"},
        ),
    }
)


_PUBLIC_OPERATION_HELP.update(
    {
        "wb_portfolio_overview": _public_help(
            "Сводка кампаний: расход, заказы, выручка, ДРР, ставки и бюджеты; закрытые даты.",
            [],
            {"payload": {"campaign_ids": [123456]}},
        ),
        "wb_campaign_diagnose": _public_help(
            "Диагноз кампании с числовыми причинами и явными порогами, без записи.",
            ["campaign_id"],
            {"payload": {"campaign_id": 123456, "days": 7}},
        ),
        "wb_get_campaigns_budgets": _public_help(
            "Свежие бюджеты до 50 кампаний без кэша.",
            ["ids"],
            {"payload": {"ids": [123456]}},
        ),
        "wb_spend_forecast": _public_help(
            "Линейный прогноз расхода по закрытым дням и срок исчерпания бюджетов.",
            [],
            {"payload": {"days": 7}},
        ),
        "wb_get_card": _public_help(
            "Карточка по nm_id с размерами chrtID и ценами; отсутствующие поля null.",
            ["nm_id"],
            {"payload": {"nm_id": 987654321}},
        ),
        "wb_get_stocks_by_nm": _public_help(
            "FBS-остатки по nm_ids с разрешением размеров; warehouse необязателен.",
            ["nm_ids"],
            {"payload": {"nm_ids": [987654321]}},
        ),
        "wb_get_warehouses": _public_help(
            "Склады продавца с id, названием, office и типом доставки.", [], {}
        ),
        "wb_changes_journal": _public_help(
            "Локальный журнал действий с before/after и подтверждением WB, включая сегодня.",
            [],
            {"payload": {"date_from": "2026-11-23", "date_to": "2026-11-23"}},
        ),
        "wb_request_log": _public_help(
            "Сводка HTTP-запросов за день. Форматы jsonl и table поддерживают фильтры и страницы.",
            ["date"],
            {"date": "2026-11-23"},
        ),
    }
)
# Statistics dates are optional and default to seven closed Moscow reporting days.
for _help_name, _required_keys in {
    "wb_get_campaign_stats": ["campaign_ids"],
    "wb_get_search_cluster_stats": ["items"],
    "wb_get_campaign_spend_history": [],
    "wb_get_budget_deposits": [],
    "wb_audit_campaigns": [],
    "wb_get_sales_funnel": ["nm_ids"],
    "wb_get_search_queries": ["nm_ids"],
    "wb_get_stock_analytics": ["nm_ids"],
    "wb_get_stock_products": [],
}.items():
    _PUBLIC_OPERATION_HELP[_help_name]["required_payload_keys"] = _required_keys
_PUBLIC_OPERATION_HELP["wb_get_search_cluster_stats"]["description"] = (
    "До 60 уникальных пар; aggregate=cluster, sort=spend, top=15, min_spend=0, since_order_only=false; поля norm_query/views/clicks/ctr/spend/orders/baskets/avg_pos/junk."
)


def _operation_help(
    mcp: SafeFastMCP, tool_name: str, plan_ttl_sec: float
) -> dict[str, object] | None:
    tool = mcp._tool_manager.get_tool(tool_name)
    if tool is None:
        return None
    spec = mcp._input_specs.get(tool_name)
    model = spec.model if spec else tool.fn_metadata.arg_model
    schema = mcp._public_schema(tool_name, spec.schema if spec else tool.parameters)
    details = _PUBLIC_OPERATION_HELP.get(tool_name, {})
    generated = schema_help(
        schema,
        model,
        cast(dict[str, Any], details.get("example", details.get("example_call", {}))),
        wrapped=spec.payload_wrapped if spec else False,
    )
    plan = tool_name.startswith("wb_plan_")
    return {
        "ok": True,
        "tool": tool_name,
        **details,
        **generated,
        "profile": mcp._profile,
        "dry_run_supported": "dry_run" in schema.get("properties", {}),
        "returns_readback": plan
        or tool_name in {"wb_apply_change", "wb_apply_changes"},
        "idempotent": bool(tool.annotations and tool.annotations.idempotentHint)
        or "idempotency_key" in generated["required_payload_keys"],
        "plan_ttl_sec": plan_ttl_sec if plan else None,
    }


_STOCK_SUMMARY_METRICS: tuple[str, ...] = (
    "ordersCount",
    "ordersSum",
    "buyoutPercent",
    "stockCount",
    "stockSum",
    "availability",
)


def _campaign_summary(raw: object) -> dict[str, object]:
    advert = as_map(raw)
    settings = as_map(advert.get("settings"))
    return {
        "id": advert.get("id"),
        "status": advert.get("status"),
        "name": settings.get("name"),
        "payment_type": settings.get("payment_type"),
        "bid_type": advert.get("bid_type"),
        "placements": settings.get("placements"),
        "nms": [
            {
                "nm_id": as_map(nm).get("nm_id"),
                "bids_kopecks": as_map(nm).get("bids_kopecks"),
            }
            for nm in as_list(advert.get("nm_settings"))
        ],
        "created": str(as_map(advert.get("timestamps")).get("created", ""))[:10],
    }


def _cluster_stats_view(
    result: dict[str, object],
    view: str,
    *,
    sort: str = "spend",
    top: int = 15,
    min_spend: float = 0,
    since_order_only: bool = False,
) -> dict[str, object]:
    """Select the global top queries across all requested campaign/product pairs."""
    if view != "summary":
        return result
    items: list[dict[str, Any]] = []
    candidates: list[tuple[int, dict[str, Any]]] = []
    total_rows = 0
    for raw_item in as_list(result.get("items")):
        item = as_map(raw_item)
        clusters = aggregate_clusters(dict(item))
        total_rows += len(clusters)
        index = len(items)
        items.append(
            {
                "campaign_id": item.get("advertId", item.get("advert_id")),
                "nm_id": item.get("nmId", item.get("nm_id")),
                "clusters": [],
                "total_rows": len(clusters),
                "returned_rows": 0,
            }
        )
        for row in clusters:
            spend = row["spend"]
            if (spend is None and min_spend > 0) or (
                spend is not None and spend < min_spend
            ):
                continue
            if since_order_only and (row["orders"] is None or row["orders"] <= 0):
                continue
            candidates.append((index, row))
    candidates.sort(
        key=lambda candidate: (
            candidate[1][sort] is None,
            -(candidate[1][sort] or 0),
            str(items[candidate[0]]["campaign_id"]),
            str(items[candidate[0]]["nm_id"]),
            candidate[1]["norm_query"],
        )
    )
    for index, row in candidates[:top]:
        items[index]["clusters"].append(row)
        items[index]["returned_rows"] += 1
    return {
        "items": items,
        "aggregate": "cluster",
        "sort": sort,
        "top": top,
        "top_scope": "request",
        "total_rows": total_rows,
        "matched_rows": len(candidates),
        "returned_rows": min(top, len(candidates)),
        "min_spend": min_spend,
        "since_order_only": since_order_only,
    }


def _spend_history_view(result: dict[str, object], view: str) -> dict[str, object]:
    """Sum WB spend-history rows by day and by campaign."""

    if view != "summary":
        return result
    by_day: dict[str, float] = {}
    sums: dict[object, float] = {}
    names: dict[object, object] = {}
    entries = result.get("data")
    unavailable = {
        "total": None,
        "by_day": None,
        "by_campaign": None,
        "missing_reason": "WB omitted the list of movements or a required amount, date or campaign ID",
    }
    if not isinstance(entries, list):
        return unavailable
    for raw_row in entries:
        row = as_map(raw_row)
        value = row.get("updSum")
        if (
            type(value) not in (int, float)
            or not isinstance(row.get("updTime"), str)
            or not isinstance(row.get("advertId"), int)
        ):
            return unavailable
        amount = float(cast(int | float, value))
        day = str(row.get("updTime", ""))[:10]
        by_day[day] = by_day.get(day, 0.0) + amount
        advert_id = row.get("advertId")
        sums[advert_id] = sums.get(advert_id, 0.0) + amount
        names[advert_id] = row.get("campName")
    return {
        "total": round(sum(sums.values()), 2),
        "by_day": [{"date": d, "sum": round(v, 2)} for d, v in sorted(by_day.items())],
        "by_campaign": [
            {"advertId": a, "campName": names[a], "sum": round(v, 2)}
            for a, v in sorted(sums.items(), key=lambda kv: -kv[1])
        ],
    }


def _campaign_stats_view(result: dict[str, object], view: str) -> dict[str, object]:
    """Trim campaign statistics before they reach the model context.

    The per-platform ``days[].apps[]`` breakdown is over 90% of the payload and
    is almost never used: callers aggregate back to a day or a campaign.
    """

    if view == "full":
        return result
    rows = result.get("data")
    if not isinstance(rows, list):
        return result

    trimmed: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        compact = {
            key: value
            for key, value in row.items()
            if key not in {"days", "boosterStats"}
        }
        if view == "daily":
            compact["days"] = [
                {key: value for key, value in day.items() if key != "apps"}
                for day in row.get("days") or []
                if isinstance(day, Mapping)
            ]
        trimmed.append(compact)
    return {"data": trimmed, "view": view}


def _stock_products_view(result: dict[str, object], view: str) -> dict[str, object]:
    """Keep the identity and trade metrics of each product, drop the rest."""

    if view == "full":
        return result
    data = result.get("data")
    if not isinstance(data, Mapping):
        return result
    items = data.get("items")
    if not isinstance(items, list):
        return result

    trimmed: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        metrics = item.get("metrics")
        compact: dict[str, object] = {
            key: item.get(key)
            for key in ("nmID", "name", "vendorCode", "subjectName")
            if item.get(key) is not None
        }
        if isinstance(metrics, Mapping):
            compact["metrics"] = {
                key: metrics[key] for key in _STOCK_SUMMARY_METRICS if key in metrics
            }
            price = metrics.get("currentPrice")
            if isinstance(price, Mapping):
                compact["metrics"]["minPrice"] = price.get("minPrice")
        trimmed.append(compact)
    return {"data": {"items": trimmed, "currency": data.get("currency")}, "view": view}


def _campaign_counts_view(result: dict[str, object], view: str) -> dict[str, object]:
    """Replace the {advertId, changeTime} pairs with a plain list of IDs."""

    if view == "full":
        return result
    adverts = result.get("adverts")
    if not isinstance(adverts, list):
        return result

    trimmed: list[dict[str, object]] = []
    for group in adverts:
        if not isinstance(group, Mapping):
            continue
        ids = [
            entry.get("advertId")
            for entry in group.get("advert_list") or []
            if isinstance(entry, Mapping) and entry.get("advertId") is not None
        ]
        trimmed.append(
            {
                "type": group.get("type"),
                "status": group.get("status"),
                "count": group.get("count", len(ids)),
                "campaign_ids": ids,
            }
        )
    return {"adverts": trimmed, "all": result.get("all"), "view": view}


_PLACEMENT_FIELDS: dict[str, tuple[str, ...]] = {
    "search": ("search",),
    "recommendations": ("recommendations",),
    "combined": ("search", "recommendations"),
}


def _verify_applied_bids(
    wb_gateway: Gateway, payload: Mapping[str, object]
) -> dict[str, object] | None:
    """Read the campaign back and report bids WB did not actually store."""

    campaign_id = payload.get("campaign_id")
    requested = payload.get("bids")
    if not isinstance(campaign_id, int) or not isinstance(requested, list):
        return None
    try:
        current = wb_gateway.read("get_campaign", {"campaign_id": campaign_id})
    except WBError:
        return {"checked": False, "reason": "campaign_read_failed"}

    adverts = current.get("adverts")
    if not isinstance(adverts, list) or not adverts:
        return {"checked": False, "reason": "campaign_not_returned"}
    stored: dict[int, Mapping[str, object]] = {}
    for advert in adverts:
        if not isinstance(advert, Mapping):
            continue
        for setting in advert.get("nm_settings") or []:
            if not isinstance(setting, Mapping):
                continue
            nm_id = setting.get("nm_id")
            bids = setting.get("bids_kopecks")
            if isinstance(nm_id, int) and isinstance(bids, Mapping):
                stored[nm_id] = bids

    mismatched: list[dict[str, object]] = []
    for bid in requested:
        if not isinstance(bid, Mapping):
            continue
        nm_id = bid.get("nm_id")
        expected = bid.get("bid_kopecks")
        placement = bid.get("placement")
        if not isinstance(nm_id, int) or not isinstance(expected, int):
            continue
        actual_bids = stored.get(nm_id)
        if actual_bids is None:
            mismatched.append({"nm_id": nm_id, "reason": "product_not_in_campaign"})
            continue
        for field in _PLACEMENT_FIELDS.get(str(placement), ()):
            actual = actual_bids.get(field)
            if actual != expected:
                mismatched.append(
                    {
                        "nm_id": nm_id,
                        "placement": field,
                        "expected_rub": expected / 100,
                        "expected_kopecks": expected,
                        "actual_rub": actual / 100 if type(actual) is int else None,
                        "actual_kopecks": actual,
                    }
                )
    if mismatched:
        return {
            "checked": True,
            "applied": False,
            "mismatched": mismatched,
            "hint": "WB confirmed the write but kept the old bid; repeat the plan.",
        }
    return {"checked": True, "applied": True}


def _bid_rubles(result: dict[str, object]) -> dict[str, object]:
    """Keep WB evidence alongside explicit public RUB fields."""

    def convert(value: object) -> object:
        if isinstance(value, list):
            return [convert(item) for item in value]
        if not isinstance(value, Mapping):
            return value
        row = {str(key): convert(item) for key, item in value.items()}
        if "bid_kopecks" in row:
            amount = row["bid_kopecks"]
            row["bid_rub"] = amount / 100 if type(amount) is int else None
        if "bids_kopecks" in row:
            row["bids_rub"] = {
                key: amount / 100 if type(amount) is int else None
                for key, amount in as_map(row["bids_kopecks"]).items()
            }
        if (
            row.get("type") in ("search", "recommendation", "combined")
            and "value" in row
        ):
            amount = row["value"]
            row["min_rub"] = amount / 100 if type(amount) is int else None
        if "norm_query" in row and "bid" in row and "bid_rub" not in row:
            row["bid_rub"] = float(row["bid"]) if type(row["bid"]) is int else None
        return row

    return cast(dict[str, object], convert(result))


def _verify_applied_cluster_bids(
    wb_gateway: Gateway, payload: Mapping[str, object]
) -> dict[str, object]:
    requested = [as_map(row) for row in as_list(payload.get("bids"))]
    pairs = {(row["campaign_id"], row["nm_id"]) for row in requested}
    try:
        current = wb_gateway.read(
            "cluster_bids",
            {
                "items": [
                    {"campaign_id": campaign_id, "nm_id": nm_id}
                    for campaign_id, nm_id in sorted(pairs)
                ]
            },
        )
    except WBError:
        return {"checked": False, "applied": False, "reason": "cluster_bid_read_failed"}
    stored = {
        (row.get("advert_id"), row.get("nm_id"), row.get("norm_query")): row
        for row in map(as_map, as_list(current.get("bids")))
    }
    mismatched = []
    for row in requested:
        actual = as_map(
            stored.get((row["campaign_id"], row["nm_id"], row["norm_query"]))
        )
        kopecks = actual.get("bid_kopecks")
        if type(kopecks) is not int:
            kopecks = (
                cast(int, actual["bid"]) * 100
                if type(actual.get("bid")) is int
                else None
            )
        expected = cast(int, row["bid_kopecks"])
        if kopecks != expected:
            mismatched.append(
                {
                    "campaign_id": row["campaign_id"],
                    "nm_id": row["nm_id"],
                    "norm_query": row["norm_query"],
                    "expected_rub": expected / 100,
                    "expected_kopecks": expected,
                    "actual_rub": kopecks / 100 if kopecks is not None else None,
                    "actual_kopecks": kopecks,
                }
            )
    return {"checked": True, "applied": not mismatched, "mismatched": mismatched}


def create_server(
    token: str | None = None,
    *,
    gateway: Gateway | None = None,
    change_store: ChangeStore | None = None,
) -> FastMCP:
    """Create the WB stdio MCP server without performing a network request."""

    runtime_token = token if token is not None else os.getenv("WB_API_TOKEN", "")
    wb_gateway: Gateway = (
        gateway if gateway is not None else WildberriesGateway(runtime_token)
    )
    plans = change_store if change_store is not None else ChangeStore()
    mcp = SafeFastMCP("wb_mcp")
    executor = WriteExecutor(wb_gateway, WriteLedger())
    pending: dict[str, ChangePlan] = {}

    def read_tool(operation: str, payload: Mapping[str, object]) -> dict[str, object]:
        try:
            return wb_gateway.read(operation, dict(payload))
        except WBError as error:
            return _gateway_error(error)

    def plan_tool(operation: str, payload: Mapping[str, object]) -> dict[str, object]:
        canonical_payload = dict(payload)
        if runtime_token and runtime_token in json.dumps(
            canonical_payload, default=str
        ):
            return _validation_error()
        validator = getattr(wb_gateway, "validate_write", None)
        try:
            if callable(validator):
                if operation == "merge_minus_phrases":
                    # Server-side op: validated as the full-list write it becomes.
                    shape = {k: v for k, v in canonical_payload.items() if k != "mode"}
                    validator("set_minus_phrases", shape)
                else:
                    validator(
                        operation,
                        {
                            k: v
                            for k, v in canonical_payload.items()
                            if k != "idempotency_key"
                        },
                    )
            if _DRY_RUN.get():
                return {
                    "ok": True,
                    "status": "dry_run",
                    "operation": operation,
                    "payload": canonical_payload,
                    "summary": _plan_summary(operation, canonical_payload),
                }
            result = _plan_result(plans.create(operation, canonical_payload))
            if operation == "update_placements":
                result["payload"] = canonical_payload
            if operation == "deposit_campaign_budget":
                result["idempotency_key"] = canonical_payload["idempotency_key"]
            if operation in {"start_campaign", "pause_campaign"}:
                result["wait_status"] = {
                    "expected": 9 if operation == "start_campaign" else 11,
                    "timeout_sec": 60,
                }
            return result
        except WBError as error:
            return _gateway_error(error)

    @mcp.tool(
        name="wb_get_seller_profile",
        description="Возвращает профиль текущего продавца Wildberries.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_seller_profile(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, EmptyPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("seller_profile", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_tariffs",
        description=(
            "Возвращает тариф WB: commission, box, pallet, return или acceptance. "
            "Для box/pallet/return обязательна дата YYYY-MM-DD."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_tariffs(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, TariffsPayload, optional=True)
        if parsed is None:
            return _validation_error()
        tariffs = cast(TariffsPayload, parsed)
        raw = _as_payload(tariffs)
        if tariffs.kind == "commission":
            return read_tool("tariffs_commission", {"locale": raw.get("locale")})
        if tariffs.kind == "acceptance":
            return read_tool(
                "acceptance_coefficients",
                {"warehouse_ids": raw["warehouse_ids"]}
                if "warehouse_ids" in raw
                else {},
            )
        return read_tool(f"tariffs_{tariffs.kind}", {"date": raw["date"]})

    @mcp.tool(
        name="wb_list_cards",
        description=(
            "Получает постраничный список карточек WB. Передайте фильтр и курсор "
            "в payload.settings; ответ содержит следующую страницу по updatedAt/nmID."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_cards(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ListCardsPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_cards", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_card_schema",
        description=(
            "Возвращает схему каталога WB: без фильтров — родительские категории; "
            "с parent_id/name — постраничные предметы; с subject_id — характеристики предмета."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_card_schema(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CardSchemaPayload, optional=True)
        if parsed is None:
            return _validation_error()
        card_schema = cast(CardSchemaPayload, parsed)
        raw = _as_payload(card_schema)
        if card_schema.subject_id is not None:
            selected: dict[str, object] = {"subject_id": card_schema.subject_id}
            if card_schema.locale is not None:
                selected["locale"] = card_schema.locale
            return read_tool("card_schema_characteristics", selected)
        if any(
            value is not None
            for value in (
                card_schema.parent_id,
                card_schema.name,
                card_schema.limit,
                card_schema.offset,
            )
        ):
            selected = {
                key: raw[key]
                for key in ("locale", "parent_id", "name", "limit", "offset")
                if key in raw
            }
            return read_tool("card_schema_subjects", selected)
        selected: dict[str, object] = (
            {"locale": card_schema.locale} if card_schema.locale is not None else {}
        )
        return read_tool("card_schema_parents", selected)

    @mcp.tool(
        name="wb_list_card_errors",
        description=(
            "Возвращает постраничные ошибки карточек WB. Передайте cursor.updatedAt и "
            "cursor.batchUUID из прошлого ответа для следующей страницы."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_card_errors(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CardErrorsPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_card_errors", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_tags",
        description="Возвращает все ярлыки карточек текущего продавца WB без пагинации.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_tags(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, EmptyPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_tags", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_prices",
        description=(
            "Возвращает постраничные цены и скидки WB. Используйте limit/offset или "
            "filter_nm_id для одного артикула WB."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_prices(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, PricesPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_prices", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_stocks",
        description=(
            "Получает остатки выбранных размеров на складе продавца WB. Нужны "
            "warehouse_id и до 1000 chrt_ids; это не общий список всех остатков."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_stocks(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, StocksPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("get_stocks", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_warehouses",
        description="Возвращает склады продавца WB без пагинации.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_warehouses(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, EmptyPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_warehouses", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_orders",
        description=(
            "Возвращает постраничные FBS-заказы WB. Передайте limit, next=0 для первой "
            "страницы и при необходимости UNIX date_from/date_to в UTC."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_orders(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, OrdersPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_orders", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_new_orders",
        description=(
            "Возвращает список новых FBS-заказов WB с доступными деталями. Это не поиск "
            "одного заказа по ID; для пагинации и фильтра дат используйте wb_list_orders."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_new_orders(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, EmptyPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_new_orders", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_order_statuses",
        description=(
            "Возвращает текущие статусы до 1000 FBS-заказов WB по order_ids. "
            "Инструмент только читает статусы и не создаёт план изменения."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_order_statuses(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, OrderStatusesPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("get_order_statuses", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_order_stickers",
        description=(
            "Генерирует стикеры до 100 FBS-заказов WB. Передайте order_ids, формат type "
            "и размеры width/height; инструмент только читает/получает файл стикеров."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_order_stickers(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, OrderStickersPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("get_order_stickers", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_supplies",
        description=(
            "Возвращает постраничные FBS-поставки WB. Передайте limit и next=0 для "
            "первой страницы, затем используйте курсор из ответа."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_supplies(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SuppliesPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("list_supplies", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_supply",
        description="Возвращает детали одной FBS-поставки WB по supply_id.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_supply(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SupplyIdPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("get_supply", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_supply_barcode",
        description=(
            "Возвращает QR/стикер FBS-поставки WB по supply_id и type. Стикер доступен "
            "для поставки в подходящем статусе WB."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_supply_barcode(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SupplyBarcodePayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("get_supply_barcode", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_update_cards",
        description=(
            "Проверяет и создаёт подтверждаемый план обновления карточек WB. Передайте "
            "полный текущий снимок cards, иначе WB очистит пропущенные поля; WB не "
            "вызывается до wb_apply_change."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_update_cards(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, UpdateCardsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("update_cards", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_save_media",
        description=(
            "Создаёт подтверждаемый план замены медиа карточки WB. mediaUrls — полный "
            "упорядоченный список: после применения он заменит все текущие медиа."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_save_media(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SaveMediaPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("save_media", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_set_prices",
        description=(
            "Создаёт подтверждаемый план изменения цен и скидок WB (до 1000 items). "
            "Перед применением WB не вызывается."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_set_prices(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SetPricesPayload, optional=False)
        if parsed is None:
            return _validation_error()
        if not cast(SetPricesPayload, parsed).items:
            return {"ok": True, "status": "no_change"}
        return plan_tool("set_prices", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_set_stocks",
        description=(
            "Создаёт подтверждаемый план записи остатков WB на одном warehouse_id. "
            "Передайте stocks с chrtId и amount; WB не вызывается до подтверждения."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_set_stocks(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SetStocksPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("set_stocks", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_manage_warehouse",
        description=(
            "Создаёт подтверждаемый план create/update/delete склада продавца WB. "
            "Для create/update нужны name и office_id, для update/delete — warehouse_id."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_manage_warehouse(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ManageWarehousePayload, optional=False)
        if parsed is None:
            return _validation_error()
        warehouse = cast(ManageWarehousePayload, parsed)
        raw = _as_payload(warehouse)
        if warehouse.action == "create":
            return plan_tool(
                "create_warehouse", {"name": raw["name"], "office_id": raw["office_id"]}
            )
        if warehouse.action == "update":
            return plan_tool(
                "update_warehouse",
                {
                    "warehouse_id": raw["warehouse_id"],
                    "name": raw["name"],
                    "office_id": raw["office_id"],
                },
            )
        return plan_tool("delete_warehouse", {"warehouse_id": raw["warehouse_id"]})

    @mcp.tool(
        name="wb_plan_cancel_order",
        description=(
            "Создаёт подтверждаемый план отмены одного FBS-заказа WB по order_id. "
            "WB не вызывается до wb_apply_change."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_cancel_order(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CancelOrderPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("cancel_order", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_create_supply",
        description=(
            "Создаёт подтверждаемый план создания FBS-поставки WB с name. WB не "
            "вызывается до wb_apply_change."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_create_supply(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CreateSupplyPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("create_supply", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_update_supply",
        description=(
            "Создаёт подтверждаемый план FBS-поставки WB: attach_orders добавляет "
            "заказы, deliver необратимо сдаёт поставку, delete удаляет её. "
            "Прямого безопасного обновления имени SDK не предоставляет."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_update_supply(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, UpdateSupplyPayload, optional=False)
        if parsed is None:
            return _validation_error()
        supply = cast(UpdateSupplyPayload, parsed)
        raw = _as_payload(supply)
        if supply.action == "attach_orders":
            return plan_tool(
                "attach_supply_orders",
                {"supply_id": raw["supply_id"], "order_ids": raw["order_ids"]},
            )
        if supply.action == "deliver":
            return plan_tool("deliver_supply", {"supply_id": raw["supply_id"]})
        return plan_tool("delete_supply", {"supply_id": raw["supply_id"]})

    @mcp.tool(
        name="wb_list_campaigns",
        description=(
            "Возвращает кампании продвижения WB. Можно фильтровать до 50 campaign_ids, "
            "статусами и типом оплаты."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_campaigns(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignListPayload, optional=True)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed)
        view = arguments.pop("view", "summary")
        result = read_tool("list_campaigns", arguments)
        if result.get("ok") is False or view != "summary":
            return result
        return {
            "adverts": [_campaign_summary(a) for a in as_list(result.get("adverts"))]
        }

    @mcp.tool(
        name="wb_get_campaign_counts",
        description=(
            "Возвращает кампании WB, сгруппированные по статусу и типу. "
            "payload.view: summary (по умолчанию) отдаёт плоский список "
            "campaign_ids без changeTime, full — полный ответ WB."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_campaign_counts(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignCountsPayload, optional=True)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed) if parsed is not None else {}
        view = str(arguments.pop("view", "summary"))
        result = read_tool("campaign_counts", {})
        if result.get("ok") is False:
            return result
        return _campaign_counts_view(result, view)

    @mcp.tool(
        name="wb_get_campaign",
        description="Возвращает данные одной кампании WB по campaign_id.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_campaign(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignIdPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("get_campaign", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_campaign_stats",
        description=(
            "Возвращает дневную статистику до 50 кампаний WB за указанный период. "
            "detail=compact (по умолчанию) отдаёт только итоги; detail=full — сырой ответ. "
            "Legacy payload.view=daily отдаёт дни без разбивки по платформам, summary — итоги "
            "кампаний, full — полный ответ WB. Разбивка days[].apps[] занимает "
            "более 90% объёма и почти никогда не нужна."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_campaign_stats(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignStatsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed)
        arguments.pop("include_today", None)
        view = str(arguments.pop("view", "summary"))
        result = read_tool("campaign_stats", arguments)
        if result.get("ok") is False:
            return result
        return _campaign_stats_view(result, view)

    @mcp.tool(
        name="wb_get_campaign_spend_history",
        description=(
            "Возвращает историю списаний и пополнений рекламного бюджета WB "
            "за период до 31 дня."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_campaign_spend_history(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SpendHistoryPayload, optional=False)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed)
        view = str(arguments.pop("view", "summary"))
        result = read_tool("campaign_spend_history", arguments)
        if result.get("ok") is False:
            return result
        return _spend_history_view(result, view)

    @mcp.tool(
        name="wb_get_campaign_bids",
        description="Возвращает рекомендованные ставки одного товара в кампании WB.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_campaign_bids(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignBidsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return _bid_rubles(read_tool("campaign_bids", _as_payload(parsed)))

    @mcp.tool(
        name="wb_get_minimum_campaign_bids",
        description=(
            "Возвращает минимальные ставки товаров кампании WB для выбранных "
            "зон размещения."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_minimum_campaign_bids(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, MinimumCampaignBidsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return _bid_rubles(read_tool("minimum_campaign_bids", _as_payload(parsed)))

    @mcp.tool(
        name="wb_get_campaign_budget",
        description="Возвращает текущий бюджет кампании WB по campaign_id.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_campaign_budget(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignIdPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("campaign_budget", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_search_cluster_stats",
        description=(
            "Возвращает дневную статистику поисковых кластеров WB за период "
            "для до 60 пар campaign_id/nm_id. Только чтение, CPM/CPC. "
            "Используйте для оценки показов, расхода и конверсий конкретных фраз."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_search_cluster_stats(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SearchClusterStatsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed)
        view = str(arguments.pop("view", "summary"))
        aggregate = arguments.pop("aggregate", "cluster")
        sort = str(arguments.pop("sort", "spend"))
        top = cast(int, arguments.pop("top", 15))
        min_spend = float(cast(float | int, arguments.pop("min_spend", 0)))
        since_order_only = bool(arguments.pop("since_order_only", False))
        result = read_tool("search_cluster_stats", arguments)
        if result.get("ok") is False:
            return result
        return _cluster_stats_view(
            result,
            "daily" if aggregate == "none" else view,
            sort=sort,
            top=top,
            min_spend=min_spend,
            since_order_only=since_order_only,
        )

    @mcp.tool(
        name="wb_get_search_clusters",
        description=(
            "Возвращает нормализованные поисковые кластеры одного товара в кампании WB. "
            "Используйте результат перед изменением минус-фраз или ставок."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_search_clusters(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SearchClustersPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("search_clusters", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_minus_phrases",
        description=(
            "Возвращает текущие минус-фразы товаров в кампаниях WB. "
            "ОБЯЗАТЕЛЬНО вызовите перед wb_plan_update_minus_phrases: запись "
            "заменяет весь список, и незачитанные фразы будут потеряны."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_minus_phrases(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ClusterPairsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        requested = _as_payload(parsed)
        return minus_pairs(
            read_tool("minus_phrases", requested), rows(requested.get("items"))
        )

    @mcp.tool(
        name="wb_get_cluster_bids",
        description=(
            "Возвращает персональные ставки поисковых кластеров. Ставка приходит "
            "в рублях за 1000 показов и перебивает общую ставку кампании."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_cluster_bids(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ClusterPairsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return _bid_rubles(read_tool("cluster_bids", _as_payload(parsed)))

    @mcp.tool(
        name="wb_get_adv_balance",
        description=(
            "Возвращает рекламный баланс кабинета: счёт, баланс и бонусы. "
            "Это отдельный от wb_get_balance счёт, именно с него пополняются кампании."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_adv_balance(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, EmptyPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("adv_balance", {})

    @mcp.tool(
        name="wb_get_budget_deposits",
        description=(
            "Возвращает историю пополнений рекламных бюджетов за период до 31 дня. "
            "Позволяет увидеть, упирается ли кампания в автопополнение: если сумма "
            "пополнений за сутки равна расходу, бюджет выкручивается в ноль."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_budget_deposits(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, DateRangePayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("budget_deposits", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_sales",
        description=(
            "Возвращает продажи и возвраты продавца WB начиная с даты-времени RFC3339."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_sales(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SalesPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("list_sales", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_sales_funnel",
        description="Возвращает воронку продаж WB по товарам и выбранному периоду.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_sales_funnel(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, NmDateRangePayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("sales_funnel", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_search_queries",
        description=(
            "Возвращает поисковую аналитику WB по товарам и датам. Ответ постраничный; "
            "используйте limit и offset."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_search_queries(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, SearchQueriesPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("search_queries", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_stock_analytics",
        description="Возвращает аналитику остатков WB по товарам и периоду.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_stock_analytics(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, StockAnalyticsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return read_tool("stock_analytics", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_stock_products",
        description=(
            "Возвращает постраничный товарный отчёт WB об остатках, заказах "
            "и оборачиваемости за период. payload.view: summary (по умолчанию) "
            "оставляет артикул, название и торговые метрики, full — полный "
            "ответ WB со ссылками на фото и помесячными разбивками."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_stock_products(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, StockProductsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed)
        view = str(arguments.pop("view", "summary"))
        result = read_tool("stock_products", arguments)
        if result.get("ok") is False:
            return result
        return _stock_products_view(result, view)

    @mcp.tool(
        name="wb_get_wb_warehouse_stocks",
        description=(
            "Возвращает текущие остатки по товарам, размерам и складам WB; "
            "ответ поддерживает limit и offset."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_wb_warehouse_stocks(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, WbWarehouseStocksPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("wb_warehouse_stocks", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_report_status",
        description=(
            "Возвращает статусы асинхронных аналитических отчётов WB. Без download_ids "
            "возвращает доступные отчёты."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_report_status(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ReportStatusPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("report_status", _as_payload(parsed))

    @mcp.tool(
        name="wb_get_balance",
        description="Возвращает баланс финансового аккаунта текущего продавца WB.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_get_balance(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, EmptyPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("balance", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_financial_documents",
        description=(
            "Возвращает финансовые документы WB. Фильтры begin_date/end_date, sort и "
            "order используются парами; limit не больше 50."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_financial_documents(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, FinancialDocumentsPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("financial_documents", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_feedbacks",
        description="Возвращает отзывы покупателей WB; по умолчанию неотвеченные.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_feedbacks(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CommunicationListPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("feedbacks", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_questions",
        description="Возвращает вопросы покупателей WB; по умолчанию неотвеченные.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_questions(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CommunicationListPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("questions", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_chats",
        description="Возвращает чаты текущего продавца WB с покупателями.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_chats(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, EmptyPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("chats", _as_payload(parsed))

    @mcp.tool(
        name="wb_list_chat_events",
        description=(
            "Возвращает события чатов с покупателями WB. Для следующей страницы передайте "
            "next из предыдущего ответа."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_list_chat_events(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ChatEventsPayload, optional=True)
        if parsed is None:
            return _validation_error()
        return read_tool("chat_events", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_update_campaign",
        description=(
            "Создаёт подтверждаемый план создания, запуска, паузы, остановки, "
            "удаления или переименования кампании WB. Для action=create по умолчанию "
            "manual CPM с размещением search/recommendations; WB не вызывается "
            "до применения."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_update_campaign(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignUpdatePayload, optional=False)
        if parsed is None:
            return _validation_error()
        campaign = cast(CampaignUpdatePayload, parsed)
        raw = _as_payload(campaign)
        if campaign.action == "create":
            return plan_tool(
                "create_campaign",
                {
                    key: raw[key]
                    for key in (
                        "name",
                        "nm_ids",
                        "bid_type",
                        "payment_type",
                        "placement_types",
                    )
                    if key in raw
                },
            )
        if campaign.action == "rename":
            return plan_tool(
                "rename_campaign",
                {"campaign_id": raw["campaign_id"], "name": raw["name"]},
            )
        return plan_tool(
            f"{campaign.action}_campaign", {"campaign_id": raw["campaign_id"]}
        )

    def plan_bid_updates(raw: dict[str, object], *, cluster: bool) -> dict[str, object]:
        requested = [as_map(row) for row in as_list(raw.get("bids"))]
        groups: dict[int, list[Mapping[str, Any]]] = {}
        for row in requested:
            campaign_id = cast(
                int, row["campaign_id"] if cluster else raw["campaign_id"]
            )
            groups.setdefault(campaign_id, []).append(row)
        bid_rows: list[dict[str, object]] = []
        for campaign_id, campaign_rows in groups.items():
            try:
                current = wb_gateway.read("get_campaign", {"campaign_id": campaign_id})
                adverts = [as_map(a) for a in as_list(current.get("adverts"))]
                advert = next((a for a in adverts if a.get("id") == campaign_id), {})
                settings = as_map(advert.get("settings"))
                placements = as_map(settings.get("placements"))
                payment_type = settings.get("payment_type")
                if payment_type not in ("cpm", "cpc"):
                    return {
                        "ok": False,
                        "error": {"kind": "campaign_state_unavailable"},
                    }
                if cluster and (
                    payment_type != "cpm" or advert.get("bid_type") != "manual"
                ):
                    return {"ok": False, "error": {"kind": "cluster_bids_unsupported"}}
                zones = {
                    "search" if cluster else str(row["placement"])
                    for row in campaign_rows
                }
                disabled = [
                    zone
                    for zone in zones
                    if any(
                        placements.get(field) is not True
                        for field in _PLACEMENT_FIELDS[zone]
                    )
                ]
                if disabled:
                    return {
                        "ok": False,
                        "error": {"kind": "zone_disabled"},
                        "campaign_id": campaign_id,
                        "zones": sorted(disabled),
                    }
                nm_ids = sorted({int(row["nm_id"]) for row in campaign_rows})
                minimums: dict[str, Any] = {"bids": []}
                for offset in range(0, len(nm_ids), 50):
                    response = wb_gateway.read(
                        "minimum_campaign_bids",
                        {
                            "campaign_id": campaign_id,
                            "nm_ids": nm_ids[offset : offset + 50],
                            "payment_type": payment_type,
                            "placement_types": sorted(
                                "recommendation" if z == "recommendations" else z
                                for z in zones
                            ),
                        },
                    )
                    minimums["bids"].extend(as_list(response.get("bids")))
            except WBError as error:
                return _gateway_error(error)
            minimum_by_pair = {
                (item.get("nm_id"), bid.get("type")): bid
                for item in map(as_map, as_list(minimums.get("bids")))
                for bid in map(as_map, as_list(item.get("bids")))
            }
            invalid: list[dict[str, object]] = []
            unavailable = False
            for row in campaign_rows:
                zone = "search" if cluster else str(row["placement"])
                minimum = as_map(
                    minimum_by_pair.get(
                        (
                            row["nm_id"],
                            "recommendation" if zone == "recommendations" else zone,
                        )
                    )
                )
                value: Any = minimum.get("value")
                valid = (
                    type(value) is int
                    and value >= 0
                    and minimum.get("currency") == "RUB"
                )
                kopecks = int(Decimal(str(row["bid_rub"])) * 100)
                if not valid or kopecks < value:
                    unavailable = unavailable or not valid
                    invalid.append(
                        {
                            "campaign_id": campaign_id,
                            "nm_id": row["nm_id"],
                            "zone": zone,
                            "min_rub": value / 100 if valid else None,
                            "requested_rub": row["bid_rub"],
                        }
                    )
                bid_rows.append(
                    {
                        "campaign_id": campaign_id,
                        "nm_id": row["nm_id"],
                        "zone": zone,
                        "bid_rub": float(row["bid_rub"]),
                        "bid_kopecks": kopecks,
                    }
                )
            if invalid:
                return {
                    "ok": False,
                    "error": {
                        "kind": "minimum_bid_unavailable"
                        if unavailable
                        else "below_minimum_bid"
                    },
                    "rows": invalid,
                }
        canonical = dict(raw)
        canonical["bids"] = [
            {
                **{k: v for k, v in row.items() if k != "bid_rub"},
                "bid_kopecks": int(Decimal(str(row["bid_rub"])) * 100),
            }
            for row in requested
        ]
        result = plan_tool(
            "update_cluster_bids" if cluster else "update_bids", canonical
        )
        result["bid_rows"] = bid_rows
        return result

    @mcp.tool(
        name="wb_plan_update_bids",
        description=(
            "Создаёт план ставок с локальной проверкой зон и минимумов. bid_rub — "
            "ставка в рублях, placement определяет зону показа."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_update_bids(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, UpdateBidsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_bid_updates(_as_payload(parsed), cluster=False)

    def _current_minus_phrases(campaign_id: object, nm_id: object) -> list[str]:
        pair = {"campaign_id": campaign_id, "nm_id": nm_id}
        current = minus_pairs(executor.read("minus_phrases", {"items": [pair]}), [pair])
        for item in rows(current.get("pairs")):
            return _normalize_phrases(item.get("phrases"))
        raise WBError(
            operation="minus_phrases",
            kind="missing_pair",
            message="WB omitted the requested campaign/product pair; refusing to overwrite unknown phrases.",
            retryable=False,
        )

    @mcp.tool(
        name="wb_plan_update_minus_phrases",
        description=(
            "Создаёт подтверждаемый план минус-фраз одного товара в кампании WB. "
            "По умолчанию mode=add: при применении текущие минус-фразы выгружаются "
            "заново, новые дописываются к ним, отправляется полный список и "
            "результат проверяется обратным чтением. mode=remove — убрать фразы. "
            "mode=replace заменяет список ЦЕЛИКОМ (пустой очищает все) — только "
            "по явной просьбе. preview показывает, что изменится. "
            "CPC не поддерживаются."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_update_minus_phrases(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, MinusPhrasesPayload, optional=False)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed)
        mode = str(arguments.pop("mode", "add"))
        arguments.pop("confirm_replace", None)
        if mode == "replace":
            return plan_tool("set_minus_phrases", arguments)
        requested = _normalize_phrases(arguments["phrases"])
        try:
            existing = _current_minus_phrases(
                arguments["campaign_id"], arguments["nm_id"]
            )
        except WBError as error:
            return _gateway_error(error)
        merged = _merge_phrases(existing, requested, mode)
        if len(merged) > MINUS_PHRASES_LIMIT:
            return _validation_error()
        result = plan_tool(
            "merge_minus_phrases", {**arguments, "phrases": requested, "mode": mode}
        )
        if result.get("ok") is not False:
            result["diff"] = {
                "added": [q for q in requested if q not in existing],
                "already_present": [q for q in requested if q in existing],
            }
            result["preview"] = {
                "current_count": len(existing),
                "result_count": len(merged),
                "changing": [
                    q for q in requested if (q in existing) == (mode == "remove")
                ],
                "unchanged": [
                    q for q in requested if (q in existing) != (mode == "remove")
                ],
            }
        return result

    @mcp.tool(
        name="wb_audit_campaigns",
        description=(
            "Аудит рекламы WB за период (рекомендуется 7 дней), только чтение, ~30 сек. "
            "Для каждой активной CPM-кампании с ручной ставкой и обеими зонами делит "
            "расход на поиск (по статистике кластеров) и остальное (реки + каталог), "
            "считает ДРР каналов и выдаёт verdict: disable_search / "
            "disable_recommendations / keep_both / both_weak. suggested_placements "
            "готов для wb_plan_update_placements. cluster_candidates — кластеры без "
            "заказов с заметным расходом: перед исключением проверьте релевантность "
            "(широкий или чужой запрос — в минус, свой с корзинами — оставить) и "
            "дописывайте к текущим минус-фразам. campaign_flags — РК с ДРР > 25% или "
            "без заказов. new=true — РК младше 7 дней, данных мало. Любые изменения "
            "показывайте пользователю и применяйте только после подтверждения."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_audit_campaigns(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, AuditPayload, optional=False)
        if not isinstance(parsed, AuditPayload):
            return _validation_error()
        try:
            return run_audit(
                wb_gateway.read,
                parsed.date_from,
                parsed.date_to,
                parsed.campaign_ids,
            )
        except WBError as error:
            return _gateway_error(error)

    @mcp.tool(
        name="wb_plan_update_placements",
        description=(
            "Создаёт подтверждаемый план включения/выключения зон показа WB: поиск "
            "(вместе с каталогом) и рекомендации. Только CPM-кампании с ручной ставкой "
            "в статусах 4/9/11; единая ставка и CPC не поддерживаются. Выключить обе "
            "зоны нельзя — для этого пауза через wb_plan_update_campaign. До 50 "
            "кампаний за вызов; лимит WB — 1 запрос в секунду."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_update_placements(payload: object = None) -> dict[str, object]:
        if isinstance(payload, Mapping) and payload.get("campaigns") == []:
            return {"ok": False, "error": {"kind": "plan_empty"}}
        parsed = _parse_payload(payload, UpdatePlacementsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        arguments = _as_payload(parsed)
        campaigns = rows(arguments.get("campaigns"))
        if not campaigns:
            return {"ok": False, "error": {"kind": "plan_empty"}}
        if any(not c["search"] and not c["recommendations"] for c in campaigns):
            return {"ok": False, "error": {"kind": "both_zones_disabled"}}
        try:
            current = wb_gateway.read("list_campaigns", {"statuses": [9]})
        except WBError as error:
            return _gateway_error(error)
        indexed = {
            c.get("id"): as_map(as_map(c.get("settings")).get("placements"))
            for c in rows(current)
        }
        targets = []
        for c in campaigns:
            before = indexed.get(c["campaign_id"])
            if before is None or any(
                type(before.get(z)) is not bool for z in ("search", "recommendations")
            ):
                return {
                    "ok": False,
                    "error": {
                        "kind": "state_unavailable",
                        "campaign_id": c["campaign_id"],
                    },
                }
            targets.append(
                {
                    "campaign_id": c["campaign_id"],
                    **{
                        z: {"before": before[z], "after": c[z]}
                        for z in ("search", "recommendations")
                    },
                }
            )
        if all(
            all(t[z]["before"] == t[z]["after"] for z in ("search", "recommendations"))
            for t in targets
        ):
            return {"ok": True, "status": "no_change", "summary": {"targets": targets}}
        result = plan_tool("update_placements", arguments)
        summary = result.get("summary")
        if isinstance(summary, dict):
            summary["targets"] = targets
        return result

    @mcp.tool(
        name="wb_plan_update_cluster_bids",
        description=(
            "Создаёт подтверждаемый план персональных ставок поисковых кластеров WB. "
            "Ставка задаётся в РУБЛЯХ за 1000 показов, не в копейках, и перебивает "
            "общую ставку кампании. Работает только на CPM-кампаниях с раздельными "
            "зонами: на авто-таргете и CPC ставки кластеров не действуют. "
            "До 100 кластеров за вызов."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_update_cluster_bids(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, UpdateClusterBidsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_bid_updates(_as_payload(parsed), cluster=True)

    @mcp.tool(
        name="wb_plan_reset_cluster_bids",
        description=(
            "Создаёт подтверждаемый план возврата кластеров на базовую ставку "
            "кампании WB, снимая персональные ставки. До 100 кластеров за вызов."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_reset_cluster_bids(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ResetClusterBidsPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("reset_cluster_bids", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_start_report",
        description=(
            "Создаёт подтверждаемый план запуска отчёта воронки продаж WB. После "
            "применения проверяйте готовность через wb_get_report_status."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_start_report(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, StartReportPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("start_report", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_reply_feedback",
        description="Создаёт подтверждаемый план публикации ответа на отзыв покупателя WB.",
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_reply_feedback(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, FeedbackReplyPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("reply_feedback", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_reply_question",
        description="Создаёт подтверждаемый план публикации ответа на вопрос покупателя WB.",
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_reply_question(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, QuestionReplyPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("reply_question", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_send_chat_message",
        description=(
            "Создаёт подтверждаемый план отправки текстового сообщения покупателю WB. "
            "reply_sign берите из wb_list_chats или wb_list_chat_events."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_send_chat_message(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, ChatMessagePayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("send_chat_message", _as_payload(parsed))

    @mcp.tool(
        name="wb_plan_deposit_campaign_budget",
        description=(
            "Создаёт подтверждаемый финансовый план пополнения бюджета кампании WB. "
            "amount указан в рублях; перед применением проверьте wb_get_campaign_budget."
        ),
        annotations=PLAN_ANNOTATIONS,
        structured_output=True,
    )
    def wb_plan_deposit_campaign_budget(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, CampaignBudgetDepositPayload, optional=False)
        if parsed is None:
            return _validation_error()
        return plan_tool("deposit_campaign_budget", _as_payload(parsed))

    @mcp.tool(
        name="wb_describe_operation",
        description=(
            "Объясняет публичный инструмент WB: обязательные ключи payload, пример и "
            "нужен ли этап plan → wb_apply_change. Не раскрывает детали SDK."
        ),
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_describe_operation(tool_name: object = None) -> dict[str, object]:
        parsed = _parse_payload(
            {"tool_name": tool_name}, DescribeOperationInput, optional=False
        )
        if parsed is None:
            return _validation_error()
        details = _operation_help(
            mcp, cast(DescribeOperationInput, parsed).tool_name, plans.ttl_sec
        )
        if details is not None:
            return details
        return {
            "ok": False,
            "error": {
                "kind": "unknown_tool",
                "message": "Неизвестный публичный инструмент WB.",
                "retryable": False,
            },
        }

    def _apply_merge_minus(payload: Mapping[str, object]) -> dict[str, object]:
        """Re-read current phrases at apply time, merge, write the full list, verify."""

        campaign_id, nm_id = payload["campaign_id"], payload["nm_id"]
        requested = [str(q) for q in as_list(payload.get("phrases"))]
        mode = str(payload.get("mode", "replace"))
        try:
            existing = _current_minus_phrases(campaign_id, nm_id)
            merged = (
                requested
                if mode == "replace"
                else _merge_phrases(existing, requested, mode)
            )
            if len(merged) > MINUS_PHRASES_LIMIT:
                return _validation_error()
        except WBError as error:
            return _gateway_error(error)
        write_error = None
        if merged != existing:
            try:
                executor.write(
                    "set_minus_phrases",
                    {"campaign_id": campaign_id, "nm_id": nm_id, "phrases": merged},
                )
            except WBError as error:
                write_error = error.as_dict()
        try:
            stored = set(_current_minus_phrases(campaign_id, nm_id))
        except WBError as error:
            return {
                "ok": True,
                "status": "applied_unverified",
                "verified": False,
                "readback_error": error.as_dict(),
                "write_error": write_error,
                "before": {"phrases": existing},
                "http_status": executor.last_http_status
                if merged != existing
                else None,
            }
        missing = [q for q in merged if q not in stored]
        leftover = [q for q in stored if q not in merged]
        return {
            "ok": not missing and not leftover,
            "status": "applied_verified"
            if not missing and not leftover
            else "applied_unverified",
            "verified": not missing and not leftover,
            "readback": {
                "campaign_id": campaign_id,
                "nm_id": nm_id,
                "phrases": sorted(stored),
            },
            "operation": "merge_minus_phrases",
            "sent": merged != existing,
            "http_status": executor.last_http_status if merged != existing else None,
            "readback_ts": executor.last_readback_ts,
            "write_error": write_error,
            "before": {"phrases": existing},
            "result": {
                "mode": mode,
                "before_count": len(existing),
                "after_count": len(stored),
                "changed": [
                    q for q in requested if (q in existing) == (mode == "remove")
                ],
            },
            "verification": {"missing": missing, "not_removed": leftover},
        }

    def seller_scope_error(
        ids: list[str], scope: str | None
    ) -> dict[str, object] | None:
        # A caller can require this profile even if the launch configuration drifted.
        if not mcp.seller_only and scope is None:
            return None
        for confirmation_id in ids:
            if confirmation_id in pending:
                operation = pending[confirmation_id].operation
            else:
                saved = executor.ledger.lookup(confirmation_id)
                operation = saved[0] if saved else plans.operation_for(confirmation_id)
            if operation not in _SELLER_WRITES:
                return {
                    "ok": False,
                    "status": "not_attempted",
                    "error": {
                        "kind": "unconfirmed_seller_operation",
                        "message": "Не найден подтверждённый план нерекламной операции продавца.",
                    },
                }
        return None

    def _apply_one(confirmation_id: str) -> dict[str, object]:
        saved = executor.ledger.lookup(confirmation_id)
        if saved is not None and confirmation_id not in pending:
            operation, payload, previous = saved
            if previous.get("status") == "pending" and operation in {
                "start_campaign",
                "pause_campaign",
                "stop_campaign",
            }:
                result = executor.wait_status(operation, payload, confirmation_id)
                executor.ledger.record(confirmation_id, operation, payload, result)
                return result
            replay = {**previous, "replayed_result": True}
            executor.ledger.record(confirmation_id, operation, payload, replay)
            return replay
        if remaining_seconds() <= 2:
            return {
                "ok": False,
                "status": "not_attempted",
                "verified": False,
                "confirmation_id": confirmation_id,
            }
        if confirmation_id in pending:
            plan = pending[confirmation_id]
            result = executor.wait_status(plan.operation, plan.payload, confirmation_id)
            if result.get("verified"):
                pending.pop(confirmation_id, None)
            executor.ledger.record(
                confirmation_id, plan.operation, plan.payload, result
            )
            return result
        try:
            plan = plans.consume(confirmation_id)
        except ConfirmationError as error:
            return _confirmation_error(error)
        if plan.operation in {"merge_minus_phrases", "set_minus_phrases"}:
            executor.ledger.record(
                confirmation_id,
                plan.operation,
                plan.payload,
                {
                    "ok": True,
                    "status": "pending",
                    "verified": False,
                    "pending_id": confirmation_id,
                },
            )
            result = _apply_merge_minus(plan.payload)
            executor.ledger.record(
                confirmation_id, plan.operation, plan.payload, result
            )
            return result
        result = executor.apply(plan.operation, plan.payload, confirmation_id)
        if result.get("status") == "not_attempted":
            plans.restore_unattempted(plan)
            return result
        if result.get("status") == "pending" and plan.operation in {
            "start_campaign",
            "pause_campaign",
            "stop_campaign",
        }:
            pending[confirmation_id] = plan
        if plan.operation in {"update_bids", "update_cluster_bids"}:
            verify = (
                _verify_applied_bids
                if plan.operation == "update_bids"
                else _verify_applied_cluster_bids
            )
            verification = verify(cast(Any, executor), plan.payload)
            result["verification"] = verification
            if verification and verification.get("applied") is True:
                result.update(status="applied_verified", verified=True)
        executor.ledger.record(confirmation_id, plan.operation, plan.payload, result)
        return result

    @mcp.tool(
        name="wb_apply_change",
        description=(
            "Однократно применяет ранее созданный план по confirmation_id. После попытки "
            "план расходуется, даже если WB вернул ошибку."
        ),
        annotations=APPLY_ANNOTATIONS,
        structured_output=True,
    )
    def wb_apply_change(
        confirmation_id: object = None, scope: object = None
    ) -> dict[str, object]:
        parsed = _parse_payload(
            {"confirmation_id": confirmation_id, "scope": scope},
            ApplyChangeInput,
            optional=False,
        )
        if parsed is None:
            return _validation_error()
        request = cast(ApplyChangeInput, parsed)
        error = seller_scope_error([request.confirmation_id], request.scope)
        return error if error else redact(_apply_one(request.confirmation_id))

    @mcp.tool(
        name="wb_apply_changes",
        description=(
            "Применяет до 50 подтверждённых планов за один вызов, по порядку, с паузой "
            "~1 с между записями (лимиты WB). Каждый план расходуется независимо; "
            "results — ответ по каждому ID в том же порядке."
        ),
        annotations=APPLY_ANNOTATIONS,
        structured_output=True,
    )
    def wb_apply_changes(
        confirmation_ids: object = None, scope: object = None
    ) -> dict[str, object]:
        parsed = _parse_payload(
            {"confirmation_ids": confirmation_ids, "scope": scope},
            ApplyChangesInput,
            optional=False,
        )
        if parsed is None:
            return _validation_error()
        request = cast(ApplyChangesInput, parsed)
        error = seller_scope_error(request.confirmation_ids, request.scope)
        if error:
            return error
        results: list[dict[str, object]] = []
        for index, confirmation_id in enumerate(request.confirmation_ids):
            if index:
                # ponytail: fixed 1.1 s gap fits WB's 1 rps write limits; no queue.
                time.sleep(min(1.1, remaining_seconds()))
            wait_token = STATUS_WAIT_LIMIT.set(5)
            try:
                outcome = redact(_apply_one(confirmation_id))
            finally:
                STATUS_WAIT_LIMIT.reset(wait_token)
            results.append({"confirmation_id": confirmation_id, **outcome})
        applied = sum(1 for r in results if r.get("verified") is True)
        pending_count = sum(1 for r in results if r.get("status") == "pending")
        unverified = sum(1 for r in results if r.get("status") == "applied_unverified")
        return {
            "ok": applied == len(results),
            "applied": applied,
            "pending": pending_count,
            "unverified": unverified,
            "failed": len(results) - applied - pending_count - unverified,
            "results": results,
        }

    mcp.register_payload_input("wb_get_seller_profile", EmptyPayload, required=False)
    mcp.register_payload_input("wb_get_tariffs", TariffsPayload, required=False)
    mcp.register_payload_input("wb_list_cards", ListCardsPayload, required=False)
    mcp.register_payload_input("wb_get_card_schema", CardSchemaPayload, required=False)
    mcp.register_payload_input("wb_list_card_errors", CardErrorsPayload, required=False)
    mcp.register_payload_input("wb_list_tags", EmptyPayload, required=False)
    mcp.register_payload_input("wb_list_prices", PricesPayload, required=False)
    mcp.register_payload_input("wb_get_stocks", StocksPayload, required=True)
    mcp.register_payload_input("wb_list_warehouses", EmptyPayload, required=False)
    mcp.register_payload_input("wb_list_orders", OrdersPayload, required=False)
    mcp.register_payload_input("wb_list_new_orders", EmptyPayload, required=False)
    mcp.register_payload_input(
        "wb_get_order_statuses", OrderStatusesPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_order_stickers", OrderStickersPayload, required=True
    )
    mcp.register_payload_input("wb_list_supplies", SuppliesPayload, required=False)
    mcp.register_payload_input("wb_get_supply", SupplyIdPayload, required=True)
    mcp.register_payload_input(
        "wb_get_supply_barcode", SupplyBarcodePayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_update_cards", UpdateCardsPayload, required=True
    )
    mcp.register_payload_input("wb_plan_save_media", SaveMediaPayload, required=True)
    mcp.register_payload_input("wb_plan_set_prices", SetPricesPayload, required=True)
    mcp.register_payload_input("wb_plan_set_stocks", SetStocksPayload, required=True)
    mcp.register_payload_input(
        "wb_plan_manage_warehouse", ManageWarehousePayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_cancel_order", CancelOrderPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_create_supply", CreateSupplyPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_update_supply", UpdateSupplyPayload, required=True
    )
    mcp.register_payload_input("wb_list_campaigns", CampaignListPayload, required=False)
    mcp.register_payload_input(
        "wb_get_campaign_counts", CampaignCountsPayload, required=False
    )
    mcp.register_payload_input("wb_get_campaign", CampaignIdPayload, required=True)
    mcp.register_payload_input(
        "wb_get_campaign_stats", CampaignStatsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_campaign_spend_history", SpendHistoryPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_campaign_bids", CampaignBidsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_minimum_campaign_bids", MinimumCampaignBidsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_campaign_budget", CampaignIdPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_search_cluster_stats", SearchClusterStatsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_search_clusters", SearchClustersPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_minus_phrases", ClusterPairsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_cluster_bids", ClusterPairsPayload, required=True
    )
    mcp.register_payload_input("wb_get_adv_balance", EmptyPayload, required=False)
    mcp.register_payload_input(
        "wb_get_budget_deposits", DateRangePayload, required=True
    )
    mcp.register_payload_input("wb_audit_campaigns", AuditPayload, required=True)
    mcp.register_payload_input(
        "wb_plan_update_placements", UpdatePlacementsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_update_cluster_bids", UpdateClusterBidsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_reset_cluster_bids", ResetClusterBidsPayload, required=True
    )
    mcp.register_payload_input("wb_list_sales", SalesPayload, required=True)
    mcp.register_payload_input("wb_get_sales_funnel", NmDateRangePayload, required=True)
    mcp.register_payload_input(
        "wb_get_search_queries", SearchQueriesPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_stock_analytics", StockAnalyticsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_stock_products", StockProductsPayload, required=True
    )
    mcp.register_payload_input(
        "wb_get_wb_warehouse_stocks", WbWarehouseStocksPayload, required=False
    )
    mcp.register_payload_input(
        "wb_get_report_status", ReportStatusPayload, required=False
    )
    mcp.register_payload_input("wb_get_balance", EmptyPayload, required=False)
    mcp.register_payload_input(
        "wb_list_financial_documents", FinancialDocumentsPayload, required=False
    )
    mcp.register_payload_input(
        "wb_list_feedbacks", CommunicationListPayload, required=False
    )
    mcp.register_payload_input(
        "wb_list_questions", CommunicationListPayload, required=False
    )
    mcp.register_payload_input("wb_list_chats", EmptyPayload, required=False)
    mcp.register_payload_input("wb_list_chat_events", ChatEventsPayload, required=False)
    mcp.register_payload_input(
        "wb_plan_update_campaign", CampaignUpdatePayload, required=True
    )
    mcp.register_payload_input("wb_plan_update_bids", UpdateBidsPayload, required=True)
    mcp.register_payload_input(
        "wb_plan_update_minus_phrases", MinusPhrasesPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_start_report", StartReportPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_reply_feedback", FeedbackReplyPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_reply_question", QuestionReplyPayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_send_chat_message", ChatMessagePayload, required=True
    )
    mcp.register_payload_input(
        "wb_plan_deposit_campaign_budget",
        CampaignBudgetDepositPayload,
        required=True,
    )
    mcp.register_root_input("wb_describe_operation", DescribeOperationInput)
    mcp.register_root_input("wb_apply_change", ApplyChangeInput)
    mcp.register_root_input("wb_apply_changes", ApplyChangesInput)

    from .transport import register_request_log

    register_request_log(mcp)

    from .analytics import register_analytics

    @mcp.tool(
        name="wb_changes_journal",
        description="История действий, выполненных через этот MCP, с результатом проверки WB.",
        annotations=READ_ANNOTATIONS,
        structured_output=True,
    )
    def wb_changes_journal(payload: object = None) -> dict[str, object]:
        parsed = _parse_payload(payload, JournalDateRangePayload, optional=True)
        if not isinstance(parsed, JournalDateRangePayload):
            return _validation_error()
        return executor.ledger.query_journal(
            parsed.date_from.isoformat(),
            parsed.date_to.isoformat(),
            campaign_id=parsed.campaign_id,
            operation=parsed.operation,
            verified=parsed.verified,
            limit=parsed.limit,
            offset=parsed.offset,
            format=parsed.format,
            timezone=parsed.timezone,
        )

    mcp.register_payload_input(
        "wb_changes_journal", JournalDateRangePayload, required=False
    )

    def composite_read_once(
        operation: str, payload: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        once = getattr(wb_gateway, "read_once", None)
        if not callable(once):
            return read_tool(operation, payload)
        try:
            return cast(dict[str, Any], once(operation, payload, timeout))
        except WBError as error:
            return _gateway_error(error)

    register_analytics(mcp, read_tool, read_once=composite_read_once)
    return mcp


def main() -> None:
    """Start the WB MCP server over standard input and output."""

    create_server().run(transport="stdio")
