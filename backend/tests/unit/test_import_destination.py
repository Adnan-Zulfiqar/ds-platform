"""Unit tests for AliExpress ship-to destination resolution."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.integrations.aliexpress.countries import (
    country_display_name,
    normalise_country_code,
)
from app.models.store import StorePlatform
from app.services.import_destination import (
    ImportDestinationService,
    country_from_store_settings,
)

pytestmark = pytest.mark.unit


class TestCountryHelpers:
    def test_normalises_alpha2(self) -> None:
        assert normalise_country_code(" gb ") == "GB"
        assert normalise_country_code("USA") is None
        assert normalise_country_code(None) is None

    def test_display_names(self) -> None:
        assert country_display_name("US") == "United States"
        assert country_display_name("GB") == "United Kingdom"


class TestStoreSettingsCountry:
    def test_reads_camel_case_country_code(self) -> None:
        assert country_from_store_settings({"countryCode": "de"}) == "DE"

    def test_ignores_blank_and_invalid(self) -> None:
        assert country_from_store_settings({"countryCode": ""}) is None
        assert country_from_store_settings({"country": "USA"}) is None
        assert country_from_store_settings(None) is None


class TestStoreCurrencyAuthority:
    """Which stores' currency an import may ask AliExpress for."""

    @staticmethod
    def service(store: object) -> ImportDestinationService:
        service = ImportDestinationService(session=MagicMock())
        service.stores.get_by_id = AsyncMock(return_value=store)  # type: ignore[method-assign]
        return service

    @pytest.mark.parametrize("platform", [StorePlatform.SHOPIFY, StorePlatform.WOOCOMMERCE])
    async def test_a_verified_store_currency_is_used(self, platform: StorePlatform) -> None:
        store = SimpleNamespace(
            platform=platform, currency="eur", currency_last_synced_at=datetime.now(UTC)
        )

        resolved = await self.service(store).resolve_currency(
            currency=None, ship_to_country="GB", store_id=uuid.uuid4()
        )

        # The store's own currency, not GB's mapped GBP.
        assert resolved == ("EUR", "verified_store")

    async def test_an_unverified_woocommerce_currency_is_not_trusted(self) -> None:
        store = SimpleNamespace(
            platform=StorePlatform.WOOCOMMERCE, currency="EUR", currency_last_synced_at=None
        )

        resolved = await self.service(store).resolve_currency(
            currency=None, ship_to_country="GB", store_id=uuid.uuid4()
        )

        assert resolved == ("GBP", "destination")

    async def test_other_platforms_keep_the_destination_currency(self) -> None:
        store = SimpleNamespace(
            platform=StorePlatform.EBAY, currency="EUR", currency_last_synced_at=datetime.now(UTC)
        )

        resolved = await self.service(store).resolve_currency(
            currency=None, ship_to_country="GB", store_id=uuid.uuid4()
        )

        assert resolved == ("GBP", "destination")
