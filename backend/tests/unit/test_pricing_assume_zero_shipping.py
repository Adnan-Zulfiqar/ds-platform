"""Pricing without a freight quote, when the merchant opts in (2026-12-17).

AliExpress product detail carries no freight figure, so a rule that refuses
to price without one never prices an import. The owner chose an explicit
opt-in: with it on, unknown shipping is counted as zero and the price says
so. These cover the arithmetic, the record of the assumption, the selling
currency a rule now stamps, and what Shopify's currency guard makes of it.
No database: transient rows only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.core.exceptions import ValidationError
from app.integrations.shopify.sync import ShopifySyncService
from app.models.product import ProductVariant
from app.models.store import StorePlatform
from app.services.pricing_engine import (
    ASSUMED_ZERO_SHIPPING,
    REVIEW_SHIPPING_COST_UNKNOWN,
    REVIEW_SUPPLIER_COST_UNKNOWN,
    calculate_price,
)
from app.services.publish_readiness import (
    CODE_PRICE_ASSUMED_ZERO_SHIPPING,
    PublishReadinessService,
)
from app.services.rule_application import VariantOutcome, _price, _VariantCostView
from app.services.rule_resolution import RuleResolution
from tests.unit.test_pricing_calculation import make_product, make_rule

pytestmark = pytest.mark.unit


def opted_in(**overrides: object) -> Any:
    return make_rule(
        markup_percent=Decimal("50"), assume_zero_shipping_when_unknown=True, **overrides
    )


class TestOffByDefault:
    def test_a_rule_that_never_heard_of_the_option_still_refuses(self) -> None:
        result = calculate_price(
            make_product(shipping=None), rule=make_rule(markup_percent=Decimal("50"))
        )

        assert result.price is None
        assert result.review_reasons == (REVIEW_SHIPPING_COST_UNKNOWN,)
        assert result.assumptions == ()

    def test_a_rule_with_the_option_off_still_refuses(self) -> None:
        rule = make_rule(markup_percent=Decimal("50"), assume_zero_shipping_when_unknown=False)

        result = calculate_price(make_product(shipping=None), rule=rule)

        assert result.price is None
        assert result.review_reasons == (REVIEW_SHIPPING_COST_UNKNOWN,)


class TestOptedIn:
    def test_unknown_shipping_is_priced_as_zero(self) -> None:
        result = calculate_price(make_product(cost="10.00", shipping=None), rule=opted_in())

        # 10.00 + 0 shipping, +50%.
        assert result.price == Decimal("15.00")
        assert result.landed.shipping_cost == Decimal("0")
        assert result.needs_review is False

    def test_the_price_says_what_it_assumed(self) -> None:
        result = calculate_price(make_product(shipping=None), rule=opted_in())

        assert result.assumptions == (ASSUMED_ZERO_SHIPPING,)
        assert REVIEW_SHIPPING_COST_UNKNOWN not in result.review_reasons

    def test_a_known_quote_is_still_used_and_nothing_is_assumed(self) -> None:
        result = calculate_price(make_product(cost="10.00", shipping="2.00"), rule=opted_in())

        assert result.price == Decimal("18.00")
        assert result.assumptions == ()

    def test_a_quote_chosen_by_a_shipping_rule_is_still_used(self) -> None:
        result = calculate_price(
            make_product(cost="10.00", shipping=None),
            rule=opted_in(),
            shipping_cost=Decimal("4.00"),
        )

        assert result.price == Decimal("21.00")
        assert result.assumptions == ()

    def test_an_unknown_item_cost_is_still_refused(self) -> None:
        """The option is about freight only. A price from no cost at all is
        still a guess, and stays one."""
        result = calculate_price(make_product(cost=None, shipping=None), rule=opted_in())

        assert result.price is None
        assert REVIEW_SUPPLIER_COST_UNKNOWN in result.review_reasons

    def test_the_profit_shown_is_the_profit_before_real_shipping(self) -> None:
        """Nothing is hidden: the figure is honest about what it counted."""
        result = calculate_price(make_product(cost="10.00", shipping=None), rule=opted_in())

        assert result.profit == Decimal("5.00")


def outcome_for(*, cost: str, currency: str | None, rule: Any) -> VariantOutcome:
    view = _VariantCostView(cost_price_min=Decimal(cost), shipping_cost=None, currency=currency)
    return VariantOutcome(
        variant_id=uuid.uuid4(),
        label="Blue",
        current_price=None,
        calculation=_price(view, rule=rule),
        resolution=RuleResolution(rule=rule, scope=None, reason="test", version=1),
    )


class TestARulePriceCarriesItsCurrency:
    """The latent defect: a rule wrote ``sell_price`` and no currency."""

    def test_the_variant_is_stamped_with_the_currency_of_its_cost(self) -> None:
        variant = ProductVariant(external_variant_id="sku-1")

        outcome_for(cost="10.00", currency="usd", rule=opted_in()).write_to(variant)

        assert variant.sell_price == Decimal("15.00")
        assert variant.sell_price_currency == "USD"

    def test_a_rule_in_its_own_currency_stamps_that_currency(self) -> None:
        variant = ProductVariant(external_variant_id="sku-1")

        outcome_for(cost="10.00", currency="GBP", rule=opted_in(currency="GBP")).write_to(variant)

        assert variant.sell_price_currency == "GBP"


class _Store:
    platform = StorePlatform.SHOPIFY

    def __init__(self, currency: str) -> None:
        self.currency = currency
        self.currency_last_synced_at = datetime.now(UTC)


class _Product:
    def __init__(self, variant: ProductVariant) -> None:
        variant.id = uuid.uuid4()
        variant.is_enabled = True
        variant.label = "Blue"
        self.variants = [variant]


class TestShopifyStillRefusesTheWrongCurrency:
    """Before the stamp, Shopify refused every rule-priced variant as priced
    in "an unrecorded currency". Now it can tell a right price from a wrong
    one, and must keep refusing the wrong one."""

    def guard(self, variant: ProductVariant, store_currency: str) -> None:
        ShopifySyncService.__new__(ShopifySyncService)._assert_variant_prices_match_store_currency(
            product=_Product(variant),  # type: ignore[arg-type]  # a stand-in row, as in test_shopify_publish_currency_guard
            store=_Store(store_currency),  # type: ignore[arg-type]  # same
        )

    def test_a_usd_rule_price_may_go_to_a_usd_store(self) -> None:
        variant = ProductVariant(external_variant_id="sku-1")
        outcome_for(cost="10.00", currency="USD", rule=opted_in()).write_to(variant)

        self.guard(variant, "USD")

    def test_a_usd_rule_price_is_refused_by_a_gbp_store(self) -> None:
        variant = ProductVariant(external_variant_id="sku-1")
        outcome_for(cost="10.00", currency="USD", rule=opted_in()).write_to(variant)

        with pytest.raises(ValidationError) as refused:
            self.guard(variant, "GBP")

        assert refused.value.details["reason"] == "selling_currency_mismatch"
        assert refused.value.details["variant_currency"] == "USD"


class _Draft:
    title = "A clear product title"
    description = "<p>Body</p>"

    def __init__(self, assumptions: list[str]) -> None:
        self.pricing_assumptions = assumptions
        self.images = [
            type("Image", (), {"url": "https://cdn.example/a.png", "deleted_at": None})()
        ]


class TestReadinessSaysSo:
    def recommendations(self, assumptions: list[str]) -> list[Any]:
        service = PublishReadinessService.__new__(PublishReadinessService)
        return service._recommendations_for(_Draft(assumptions))  # type: ignore[arg-type]  # a stand-in row

    def test_a_price_that_assumed_zero_shipping_is_called_out(self) -> None:
        items = self.recommendations([ASSUMED_ZERO_SHIPPING])

        assert [item.code for item in items] == [CODE_PRICE_ASSUMED_ZERO_SHIPPING]
        assert "assumed zero shipping" in items[0].message
        assert "margin" in items[0].message

    def test_a_price_with_a_real_quote_gets_no_such_note(self) -> None:
        assert self.recommendations([]) == []
