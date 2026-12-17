"""A draft's variants as WooCommerce variations: the pure part.

What attributes a product gets, what each variation is called and sold for,
and how a batch answer is read. No database and no HTTP.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from app.integrations.woocommerce.variations import (
    FALLBACK_ATTRIBUTE,
    batch_errors,
    variable_terms,
    variation_sku,
)
from app.models.product import ProductVariant

pytestmark = pytest.mark.unit


def variant(
    label: str | None,
    *,
    external: str = "1",
    price: str | None = "9.99",
    currency: str | None = "GBP",
    stock: int = 5,
) -> ProductVariant:
    return ProductVariant(
        id=uuid.uuid4(),
        external_variant_id=external,
        label=label,
        sell_price=None if price is None else Decimal(price),
        sell_price_currency=currency,
        stock_quantity=stock,
    )


class TestAttributesFromTheSupplierOptions:
    def test_colour_and_size_become_two_attributes(self) -> None:
        terms = variable_terms(
            [
                variant("Color: Red / Size: S", external="1"),
                variant("Color: Red / Size: M", external="2"),
                variant("Color: Blue / Size: S", external="3"),
            ]
        )

        assert terms.attributes == (("Color", ("Red", "Blue")), ("Size", ("S", "M")))
        assert [v.options for v in terms.variations] == [
            (("Color", "Red"), ("Size", "S")),
            (("Color", "Red"), ("Size", "M")),
            (("Color", "Blue"), ("Size", "S")),
        ]

    def test_the_order_does_not_depend_on_the_order_the_rows_arrive_in(self) -> None:
        a = variant("Color: Red", external="1")
        b = variant("Color: Blue", external="2")

        assert variable_terms([a, b]).attributes == variable_terms([b, a]).attributes


class TestLabelsThatAreNotAttributes:
    """Anything ambiguous becomes one attribute with one value per variant,
    so no choice can ever match two variations."""

    def test_a_plain_label_is_used_whole(self) -> None:
        terms = variable_terms([variant("Large", external="1"), variant("Small", external="2")])

        assert terms.attributes == ((FALLBACK_ATTRIBUTE, ("Large", "Small")),)

    def test_variants_with_different_attribute_names_fall_back(self) -> None:
        terms = variable_terms(
            [variant("Color: Red", external="1"), variant("Size: M", external="2")]
        )

        assert terms.attributes == ((FALLBACK_ATTRIBUTE, ("Color: Red", "Size: M")),)

    def test_two_variants_that_read_the_same_are_told_apart(self) -> None:
        terms = variable_terms(
            [variant("Color: Red", external="1"), variant("Color: Red", external="2")]
        )

        assert terms.attributes == ((FALLBACK_ATTRIBUTE, ("Color: Red", "Color: Red (2)")),)

    def test_a_variant_with_no_label_is_named_by_its_supplier_id(self) -> None:
        terms = variable_terms([variant(None, external="A7"), variant("Large", external="B1")])

        assert terms.attributes == ((FALLBACK_ATTRIBUTE, ("A7", "Large")),)

    def test_an_attribute_named_twice_in_one_label_falls_back(self) -> None:
        terms = variable_terms(
            [
                variant("Color: Red / Color: Dark", external="1"),
                variant("Color: Blue", external="2"),
            ]
        )

        assert terms.attributes[0][0] == FALLBACK_ATTRIBUTE


class TestWhatEachVariationSells:
    def test_each_variation_has_its_own_price_stock_and_sku(self) -> None:
        cheap = variant("Size: S", external="1", price="5.00", stock=3)
        dear = variant("Size: L", external="2", price="7.50", stock=0)

        small, large = variable_terms([cheap, dear]).variations

        assert (small.price, small.quantity, small.sku) == (Decimal("5.00"), 3, f"dpv-{cheap.id}")
        assert (large.price, large.quantity, large.sku) == (Decimal("7.50"), 0, f"dpv-{dear.id}")

    def test_the_stock_setting_replaces_supplier_stock_but_not_an_empty_shelf(self) -> None:
        stocked = variant("Size: S", external="1", stock=40)
        empty = variant("Size: L", external="2", stock=0)

        small, large = variable_terms([stocked, empty], publish_quantity=5).variations

        assert (small.quantity, large.quantity) == (5, 0)

    def test_unpriced_and_foreign_variants_are_counted(self) -> None:
        terms = variable_terms(
            [
                variant("Size: S", external="1", price=None),
                variant("Size: M", external="2", currency="usd"),
                variant("Size: L", external="3", stock=0),
            ]
        )

        assert terms.unpriced == 1
        assert terms.currencies == {"USD", "GBP"}
        assert terms.in_stock == 2

    def test_the_sku_is_the_variant_id_so_a_retry_finds_it(self) -> None:
        variant_id = uuid.uuid4()

        assert variation_sku(variant_id) == f"dpv-{variant_id}"
        assert len(variation_sku(variant_id)) == 40


class TestReadingABatchAnswer:
    def test_a_clean_answer_has_no_errors(self) -> None:
        assert batch_errors({"create": [{"id": 1}], "update": [{"id": 2}]}) == []

    def test_a_refused_object_is_found_inside_a_200(self) -> None:
        answer = {
            "create": [
                {"id": 1},
                {"id": 0, "error": {"code": "product_invalid_sku", "message": "Duplicate SKU."}},
            ]
        }

        assert batch_errors(answer) == ["Duplicate SKU."]

    def test_an_answer_that_is_not_an_object_is_an_error(self) -> None:
        assert batch_errors([]) == ["WooCommerce did not return the variations."]
