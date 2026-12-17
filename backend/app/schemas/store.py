"""Store API schemas. Credentials never appear here."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import Field, SecretStr

from app.models.store import StorePlatform, StoreStatus
from app.schemas.base import CamelCaseModel


class StoreCreate(CamelCaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    platform: StorePlatform = StorePlatform.MANUAL
    storefront_url: str | None = Field(default=None, max_length=1024)
    external_store_id: str | None = Field(default=None, max_length=128)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    timezone: str = Field(default="UTC", max_length=64)
    settings: dict[str, Any] = Field(default_factory=dict)
    inventory_sync_enabled: bool = True
    pricing_sync_enabled: bool = True
    order_sync_enabled: bool = True
    #: Plain credentials accepted once, encrypted at rest, never returned.
    credentials: dict[str, str] | None = None


class StoreUpdate(CamelCaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    storefront_url: str | None = None
    status: StoreStatus | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    timezone: str | None = None
    settings: dict[str, Any] | None = None
    inventory_sync_enabled: bool | None = None
    pricing_sync_enabled: bool | None = None
    order_sync_enabled: bool | None = None
    credentials: dict[str, str] | None = None


class StoreRead(CamelCaseModel):
    id: uuid.UUID
    name: str
    slug: str
    platform: StorePlatform
    status: StoreStatus
    storefront_url: str | None
    external_store_id: str | None
    currency: str
    #: Null until Shopify GraphQL shop.currencyCode has been synced successfully.
    currency_last_synced_at: datetime | None = None
    timezone: str
    settings: dict[str, Any]
    inventory_sync_enabled: bool
    pricing_sync_enabled: bool
    order_sync_enabled: bool
    last_sync_at: datetime | None
    last_activity_at: datetime | None
    last_error: str | None
    health_score: int
    created_at: datetime
    updated_at: datetime


class StoreCurrencyRefreshRead(CamelCaseModel):
    """Result of an explicit Shopify selling-currency refresh."""

    store_id: uuid.UUID
    currency: str
    currency_last_synced_at: datetime
    source: str = "shopify_graphql_shop_currency_code"


class StoreStatisticsRead(CamelCaseModel):
    total_stores: int
    by_status: dict[str, int]
    connected: int
    with_errors: int
    product_count: int
    last_activity_at: datetime | None


class WooCommerceConnectRequest(CamelCaseModel):
    """Track E7 W1. The key and secret are accepted once, verified against the
    store, encrypted, and never returned."""

    name: str = Field(default="", max_length=255)
    site_url: str = Field(min_length=8, max_length=1024)
    consumer_key: SecretStr
    consumer_secret: SecretStr


class WooCommercePublishRequest(CamelCaseModel):
    """Publish one draft to a WooCommerce store.

    Its own type rather than the shared publish request, so ``as_draft`` is
    not accepted (and silently ignored) by the Shopify and eBay endpoints.
    """

    product_id: uuid.UUID
    store_id: uuid.UUID | None = None
    expected_updated_at: datetime | None = None
    #: Create the product with WooCommerce's ``draft`` status instead of
    #: putting it on the storefront. Default: publish live, as before.
    as_draft: bool = False
