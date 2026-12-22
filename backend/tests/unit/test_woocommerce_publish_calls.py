"""How many store requests writing a product's variations costs.

Each request to a WooCommerce store boots WordPress, so the count is the
cost. HTTP is an ``httpx.MockTransport``; there is no database: the method
under test only talks to the store.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from unittest.mock import MagicMock

import httpx
import pytest

from app.integrations.woocommerce import client as woo
from app.integrations.woocommerce.client import WooCommerceClient
from app.integrations.woocommerce.publish import WooCommercePublishService
from app.integrations.woocommerce.variations import variable_terms, variation_sku
from app.models.product import ProductVariant

pytestmark = pytest.mark.unit

PARENT = "501"


def variant(label: str, external: str) -> ProductVariant:
    return ProductVariant(
        id=uuid.uuid4(),
        external_variant_id=external,
        label=label,
        sell_price=Decimal("9.99"),
        sell_price_currency="GBP",
        stock_quantity=5,
    )


def store(
    monkeypatch: pytest.MonkeyPatch, existing: list[dict[str, object]]
) -> tuple[WooCommerceClient, list[httpx.Request]]:
    """A store whose product ``PARENT`` already has ``existing`` variations."""
    seen: list[httpx.Request] = []
    next_id = iter(range(900, 1000))

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=existing)
        sent = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "create": [
                    {"id": next(next_id), "sku": item["sku"]} for item in sent.get("create", [])
                ],
                "update": [{"id": item["id"]} for item in sent.get("update", [])],
            },
        )

    monkeypatch.setattr(woo, "_resolver", lambda _host: ["93.184.216.34"])
    monkeypatch.setattr(woo, "_transport", httpx.MockTransport(handler))
    return (
        WooCommerceClient(
            site_url="https://shop.example.com",
            consumer_key="ck_" + "a" * 40,
            consumer_secret="cs_" + "b" * 40,
        ),
        seen,
    )


def calls(seen: list[httpx.Request]) -> list[tuple[str, str]]:
    return [(r.method, r.url.path.removeprefix("/wp-json/wc/v3")) for r in seen]


async def test_a_product_created_by_this_publish_is_not_asked_for_its_variations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, seen = store(monkeypatch, existing=[])
    red, blue = variant("Color: Red", "1"), variant("Color: Blue", "2")

    variant_map = await WooCommercePublishService(MagicMock())._write_variations(
        client, PARENT, variable_terms([red, blue]), known_images={}, parent_is_new=True
    )

    assert calls(seen) == [("POST", f"/products/{PARENT}/variations/batch")]
    assert variant_map == {str(red.id): "900", str(blue.id): "901"}


async def test_a_product_the_store_already_has_is_asked_so_a_retry_makes_no_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first attempt made ``red`` before it failed. The retry must find
    it by SKU and update it, and create only ``blue``."""
    red, blue = variant("Color: Red", "1"), variant("Color: Blue", "2")
    client, seen = store(monkeypatch, existing=[{"id": 77, "sku": variation_sku(red.id)}])

    variant_map = await WooCommercePublishService(MagicMock())._write_variations(
        client, PARENT, variable_terms([red, blue]), known_images={}
    )

    assert calls(seen) == [
        ("GET", f"/products/{PARENT}/variations"),
        ("POST", f"/products/{PARENT}/variations/batch"),
    ]
    sent = json.loads(seen[1].content)
    assert [item["sku"] for item in sent["create"]] == [variation_sku(blue.id)]
    assert [item["id"] for item in sent["update"]] == [77]
    assert variant_map == {str(red.id): "77", str(blue.id): "900"}
