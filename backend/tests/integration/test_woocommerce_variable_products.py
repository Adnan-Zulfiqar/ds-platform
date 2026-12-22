"""Multi-variant drafts on WooCommerce: a variable product and its variations.

Owner decision 2026-12-17. Real Postgres (migrations), through the API. The
store is the W2 in-memory fake, which keeps variations the way REST API v3
documents them: ``GET /products/{id}/variations`` and
``POST /products/{id}/variations/batch``. **No real WooCommerce site has seen
any of this**; what a live store does with these requests is not verified.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import set_tenant_id
from app.integrations.woocommerce.price_quantity import WooCommercePriceQuantitySync
from app.models.product import Product, ProductImage, ProductSource, ProductStatus, ProductVariant
from app.models.shopify import ListingSyncStatus, StoreListing
from app.models.store import Store
from tests.integration.test_ebay_c1_api import auth_header
from tests.integration.test_woocommerce_publish import (
    PUBLISH,
    READINESS,
    FakeWoo,
    connected,
    shop,  # noqa: F401 -- the fixture, re-exported for this module
)

pytestmark = pytest.mark.integration

#: label, price, stock
MUGS = (
    ("Color: Red / Size: S", "10.00", 4),
    ("Color: Red / Size: L", "12.00", 0),
    ("Color: Blue / Size: S", "11.00", 9),
)


async def variable_draft(
    db_session: AsyncSession,
    owner: dict[str, Any],
    specs: tuple[tuple[str, str | None, int], ...] = MUGS,
    *,
    currency: str = "GBP",
) -> tuple[uuid.UUID, list[ProductVariant]]:
    tenant_id = uuid.UUID(str(owner["identity"]["tenant"]["id"]))
    set_tenant_id(tenant_id)
    product = Product(
        tenant_id=tenant_id,
        source=ProductSource.MANUAL,
        external_id=f"wv-{uuid.uuid4().hex[:10]}",
        title="Ceramic mug",
        description="<p>A sturdy mug.</p>",
        status=ProductStatus.DRAFT,
        currency=currency,
    )
    db_session.add(product)
    await db_session.flush()
    db_session.add(
        ProductImage(
            tenant_id=tenant_id,
            product_id=product.id,
            url="https://cdn.example/mug.jpg",
            position=0,
        )
    )
    variants = [
        ProductVariant(
            tenant_id=tenant_id,
            product_id=product.id,
            external_variant_id=f"sku-{position}",
            label=label,
            sell_price=None if price is None else Decimal(price),
            sell_price_currency=currency,
            stock_quantity=stock,
            image_url=f"https://cdn.example/mug-{position}.jpg",
        )
        for position, (label, price, stock) in enumerate(specs)
    ]
    db_session.add_all(variants)
    await db_session.flush()
    return product.id, variants


async def publish(
    client: AsyncClient,
    owner: dict[str, Any],
    product_id: uuid.UUID,
    store_id: str,
    **extra: Any,
) -> Any:
    return await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id, **extra},
        headers=auth_header(owner),
    )


def by_sku(shop: FakeWoo, parent_id: int) -> dict[str, dict[str, Any]]:  # noqa: F811
    return {str(v["sku"]): v for v in shop.variations[parent_id].values()}


async def listing_for(db_session: AsyncSession, product_id: uuid.UUID) -> StoreListing:
    listing = await db_session.scalar(
        sa.select(StoreListing)
        .where(StoreListing.product_id == product_id)
        .execution_options(populate_existing=True)
    )
    assert listing is not None
    return listing


# -- Readiness ----------------------------------------------------------------


async def test_several_variants_no_longer_block_a_woocommerce_publish(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(db_session, owner)

    ready = await client.post(
        READINESS,
        json={"productId": str(product_id), "storeId": store_id},
        headers=auth_header(owner),
    )

    assert ready.json()["canPublish"] is True, ready.text
    assert ready.json()["blockers"] == []


async def test_every_enabled_variant_needs_a_price_in_the_stores_currency(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(
        db_session, owner, (("Size: S", None, 3), ("Size: M", "9.00", 3), ("Size: L", "9.00", 3))
    )
    variants[2].sell_price_currency = "USD"
    await db_session.flush()

    ready = await client.post(
        READINESS,
        json={"productId": str(product_id), "storeId": store_id},
        headers=auth_header(owner),
    )

    blockers = {b["code"]: b["message"] for b in ready.json()["blockers"]}
    assert set(blockers) == {"price_missing", "selling_currency_mismatch"}
    assert "1 of 3" in blockers["price_missing"]
    assert "USD" in blockers["selling_currency_mismatch"]
    refused = await publish(client, owner, product_id, store_id)
    assert refused.status_code in (409, 422)
    assert shop.products == {}


async def test_a_product_with_nothing_in_stock_on_any_variant_is_blocked(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(
        db_session, owner, (("Size: S", "9.00", 0), ("Size: M", "9.00", 0))
    )

    ready = await client.post(
        READINESS,
        json={"productId": str(product_id), "storeId": store_id},
        headers=auth_header(owner),
    )

    assert [b["code"] for b in ready.json()["blockers"]] == ["quantity_missing"]


# -- First publish ------------------------------------------------------------


async def test_publish_creates_a_variable_product_with_one_variation_per_variant(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)

    response = await publish(client, owner, product_id, store_id)

    assert response.status_code == 200, response.text
    [parent] = shop.products.values()
    assert parent["type"] == "variable"
    assert parent["sku"] == f"dp-{product_id}"
    assert parent["manage_stock"] is False and "regular_price" not in parent
    assert parent["images"] == [{"src": "https://cdn.example/mug.jpg"}]
    assert parent["attributes"] == [
        {
            "name": "Color",
            "position": 0,
            "visible": True,
            "variation": True,
            "options": ["Red", "Blue"],
        },
        {"name": "Size", "position": 1, "visible": True, "variation": True, "options": ["S", "L"]},
    ]

    remote = by_sku(shop, parent["id"])
    assert set(remote) == {f"dpv-{v.id}" for v in variants}
    red_small = remote[f"dpv-{variants[0].id}"]
    assert red_small["regular_price"] == "10.00"
    assert red_small["stock_quantity"] == 4 and red_small["manage_stock"] is True
    assert red_small["status"] == "publish"
    assert red_small["attributes"] == [
        {"name": "Color", "option": "Red"},
        {"name": "Size", "option": "S"},
    ]
    assert red_small["image"] == {"src": "https://cdn.example/mug-0.jpg"}
    # A variant with no stock is listed, as out of stock.
    assert remote[f"dpv-{variants[1].id}"]["stock_quantity"] == 0


async def test_the_listing_remembers_which_variation_is_which_variant(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)

    await publish(client, owner, product_id, store_id)

    [parent] = shop.products.values()
    remote = by_sku(shop, parent["id"])
    listing = await listing_for(db_session, product_id)
    assert listing.external_product_id == str(parent["id"])
    assert listing.external_variant_map == {
        str(v.id): str(remote[f"dpv-{v.id}"]["id"]) for v in variants
    }


async def test_a_live_publish_goes_live_only_after_its_variations_exist(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """A variable product with no variations shows as unavailable."""
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(db_session, owner)

    response = await publish(client, owner, product_id, store_id)

    [parent] = shop.products.values()
    writes = [c for c in shop.calls if c[0] in ("POST", "PUT")]
    assert writes == [
        ("POST", "/products"),
        ("POST", f"/products/{parent['id']}/variations/batch"),
        ("PUT", f"/products/{parent['id']}"),
    ]
    assert shop.writes[0]["status"] == "draft"
    assert shop.writes[-1] == {"status": "publish"}
    assert parent["status"] == "publish"
    assert response.json()["onlineStorePublished"] is True
    listing = await listing_for(db_session, product_id)
    assert listing.online_store_published is True and listing.published_at is not None


async def test_as_draft_leaves_a_variable_product_as_a_woocommerce_draft(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)

    response = await publish(client, owner, product_id, store_id, asDraft=True)

    assert response.status_code == 200, response.text
    [parent] = shop.products.values()
    assert parent["type"] == "variable" and parent["status"] == "draft"
    assert len(shop.variations[parent["id"]]) == len(variants)
    assert [c for c in shop.calls if c[0] == "PUT"] == []
    assert response.json()["onlineStorePublished"] is False
    listing = await listing_for(db_session, product_id)
    assert listing.online_store_published is False and listing.published_at is None


async def test_labels_that_are_not_attributes_become_one_option_attribute(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(
        db_session, owner, (("Large", "9.00", 2), ("Small", "8.00", 2))
    )

    await publish(client, owner, product_id, store_id)

    [parent] = shop.products.values()
    assert [(a["name"], a["options"]) for a in parent["attributes"]] == [
        ("Option", ["Large", "Small"])
    ]


# -- What a publish costs the store -------------------------------------------


async def test_a_new_variable_product_is_not_asked_for_its_variations(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """Every request boots WordPress. A product this publish has just
    created has no variations, so listing them first is a wasted request."""
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(db_session, owner)
    shop.calls.clear()

    await publish(client, owner, product_id, store_id)

    [parent] = shop.products.values()
    assert shop.calls == [
        ("GET", "/products"),  # the search by SKU that keeps a retry from duplicating
        ("POST", "/products"),
        ("POST", f"/products/{parent['id']}/variations/batch"),
        ("PUT", f"/products/{parent['id']}"),
    ]


async def test_a_republish_still_lists_the_variations_it_must_match(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """The listing is what lets a second publish update, not duplicate."""
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(db_session, owner)
    await publish(client, owner, product_id, store_id)
    [parent] = shop.products.values()
    shop.calls.clear()

    await publish(client, owner, product_id, store_id)

    assert shop.calls == [
        ("GET", f"/products/{parent['id']}"),
        ("PUT", f"/products/{parent['id']}"),
        ("GET", f"/products/{parent['id']}/variations"),
        ("POST", f"/products/{parent['id']}/variations/batch"),
    ]
    assert len(shop.variations[parent["id"]]) == 3


# -- Republish ----------------------------------------------------------------


async def test_a_second_publish_updates_the_same_parent_and_variations(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    await publish(client, owner, product_id, store_id)
    [parent] = shop.products.values()
    ids_before = set(shop.variations[parent["id"]])
    variants[0].sell_price = Decimal("10.50")
    await db_session.flush()
    shop.calls.clear()
    shop.writes.clear()

    again = await publish(client, owner, product_id, store_id)

    assert again.status_code == 200, again.text
    assert again.json()["updated"] is True
    assert len(shop.products) == 1
    assert set(shop.variations[parent["id"]]) == ids_before
    batch = shop.writes[-1]
    assert "create" not in batch and len(batch["update"]) == 3
    assert by_sku(shop, parent["id"])[f"dpv-{variants[0].id}"]["regular_price"] == "10.50"
    # Images are sent on create only: a re-save would copy them into the
    # site's media library again.
    assert "images" not in shop.writes[0]
    assert all("image" not in item for item in batch["update"])


async def test_a_retry_after_a_lost_answer_adopts_the_variations_by_sku(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """The first attempt wrote everything and its answer never arrived, so
    there is no listing row and no variation map to go by."""
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    shop.products[55] = {
        "id": 55,
        "sku": f"dp-{product_id}",
        "status": "draft",
        "type": "variable",
    }
    shop.variations[55] = {
        7000 + n: {"id": 7000 + n, "sku": f"dpv-{v.id}", "status": "publish"}
        for n, v in enumerate(variants)
    }

    response = await publish(client, owner, product_id, store_id)

    assert response.status_code == 200, response.text
    assert list(shop.products) == [55]
    assert set(shop.variations[55]) == {7000, 7001, 7002}
    listing = await listing_for(db_session, product_id)
    assert listing.external_variant_map == {
        str(v.id): str(7000 + n) for n, v in enumerate(variants)
    }


async def test_a_disabled_variant_is_switched_off_on_the_store_not_deleted(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    await publish(client, owner, product_id, store_id)
    [parent] = shop.products.values()
    variants[2].is_enabled = False
    await db_session.flush()

    again = await publish(client, owner, product_id, store_id)

    assert again.status_code == 200, again.text
    remote = by_sku(shop, parent["id"])
    assert len(remote) == 3, "nothing is deleted"
    assert remote[f"dpv-{variants[2].id}"]["status"] == "private"
    assert remote[f"dpv-{variants[0].id}"]["status"] == "publish"
    assert "DELETE" not in {method for method, _ in shop.calls}
    listing = await listing_for(db_session, product_id)
    assert str(variants[2].id) not in listing.external_variant_map
    # Blue is no longer an option a shopper is offered.
    assert parent["attributes"][0]["options"] == ["Red"]


async def test_enabling_the_variant_again_brings_the_same_variation_back(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    await publish(client, owner, product_id, store_id)
    [parent] = shop.products.values()
    original = by_sku(shop, parent["id"])[f"dpv-{variants[2].id}"]["id"]
    variants[2].is_enabled = False
    await db_session.flush()
    await publish(client, owner, product_id, store_id)
    variants[2].is_enabled = True
    await db_session.flush()

    await publish(client, owner, product_id, store_id)

    back = by_sku(shop, parent["id"])[f"dpv-{variants[2].id}"]
    assert back["id"] == original and back["status"] == "publish"
    assert len(shop.variations[parent["id"]]) == 3


async def test_a_new_variant_is_added_to_the_existing_product(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    await publish(client, owner, product_id, store_id)
    [parent] = shop.products.values()
    added = ProductVariant(
        tenant_id=variants[0].tenant_id,
        product_id=product_id,
        external_variant_id="sku-9",
        label="Color: Blue / Size: L",
        sell_price=Decimal("13.00"),
        sell_price_currency="GBP",
        stock_quantity=2,
    )
    db_session.add(added)
    await db_session.flush()
    shop.writes.clear()

    await publish(client, owner, product_id, store_id)

    batch = shop.writes[-1]
    assert [item["sku"] for item in batch["create"]] == [f"dpv-{added.id}"]
    assert len(batch["update"]) == 3
    assert len(shop.variations[parent["id"]]) == 4 and len(shop.products) == 1


async def test_a_variation_the_merchant_added_in_wordpress_is_left_alone(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(db_session, owner)
    await publish(client, owner, product_id, store_id)
    [parent] = shop.products.values()
    shop.variations[parent["id"]][1] = {"id": 1, "sku": "their-own", "status": "publish"}

    await publish(client, owner, product_id, store_id)

    assert shop.variations[parent["id"]][1] == {"id": 1, "sku": "their-own", "status": "publish"}


async def test_a_variation_the_store_refuses_fails_the_publish_and_a_retry_recovers(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """The batch endpoint answers 200 with the refusal inside. Treating
    that as success would record a product as published with a variant
    missing."""
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    shop.refuse_variation_sku = f"dpv-{variants[1].id}"

    refused = await publish(client, owner, product_id, store_id)

    assert refused.status_code == 422
    assert refused.json()["code"] == "woocommerce_rejected"
    [parent] = shop.products.values()
    assert parent["status"] == "draft", "never went live half-built"

    shop.refuse_variation_sku = None
    retried = await publish(client, owner, product_id, store_id)

    assert retried.status_code == 200, retried.text
    assert len(shop.products) == 1
    assert len(shop.variations[parent["id"]]) == 3


async def test_each_image_is_downloaded_once_and_variations_go_in_small_batches(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """Production, 2026-12-18: 60 variations in one batch, each with an
    image WordPress had to download, outlived the request timeout and the
    retry duplicated variations. AliExpress variants share one image per
    colour, so each image is downloaded once and then sent by media id."""
    owner, store_id = await connected(client)
    specs = tuple(
        (f"Color: {colour} / Size: {size}", "10.00", 3)
        for colour in ("Red", "Blue", "Green")
        for size in ("XS", "S", "M", "L", "XL", "2XL", "3XL", "4XL", "5XL")
    )
    product_id, variants = await variable_draft(db_session, owner, specs)
    colour_image = {
        "Red": "https://cdn.example/mug.jpg",  # also the parent's image
        "Blue": "https://cdn.example/blue.jpg",
        "Green": "https://cdn.example/green.jpg",
    }
    for variant in variants:
        variant.image_url = colour_image[variant.label.split(" / ")[0].removeprefix("Color: ")]
    await db_session.flush()

    response = await publish(client, owner, product_id, store_id)

    assert response.status_code == 200, response.text
    assert sorted(shop.downloads) == sorted(colour_image.values()), "one download per image"
    batches = [
        w
        for (method, path), w in zip(
            [c for c in shop.calls if c[0] in ("POST", "PUT")], shop.writes, strict=True
        )
        if path.endswith("/variations/batch")
    ]
    assert all(len(b.get("create") or []) <= 20 for b in batches)
    [parent] = shop.products.values()
    remote = by_sku(shop, parent["id"])
    assert len(remote) == len(variants) == 27
    assert all("image" in v for v in remote.values()), "every variation has its picture"
    red = [v for v in variants if v.label.startswith("Color: Red")]
    assert all("id" in remote[f"dpv-{v.id}"]["image"] for v in red), "reused from the parent"


# -- Simple products, and moving between the two --------------------------------


async def test_a_draft_with_one_enabled_variant_is_still_a_simple_product(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, _ = await variable_draft(db_session, owner, (("Size: S", "9.00", 3),))

    response = await publish(client, owner, product_id, store_id)

    assert response.status_code == 200, response.text
    [remote] = shop.products.values()
    assert remote["type"] == "simple"
    assert remote["regular_price"] == "9.00" and remote["stock_quantity"] == 3
    assert shop.variations == {}
    assert (await listing_for(db_session, product_id)).external_variant_map == {}


async def test_a_simple_product_becomes_variable_when_its_draft_gains_variants(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner, (("Size: S", "9.00", 3),))
    await publish(client, owner, product_id, store_id)
    db_session.add(
        ProductVariant(
            tenant_id=variants[0].tenant_id,
            product_id=product_id,
            external_variant_id="sku-9",
            label="Size: L",
            sell_price=Decimal("9.50"),
            sell_price_currency="GBP",
            stock_quantity=1,
        )
    )
    await db_session.flush()

    again = await publish(client, owner, product_id, store_id)

    assert again.status_code == 200, again.text
    [remote] = shop.products.values()
    assert remote["type"] == "variable"
    assert len(shop.variations[remote["id"]]) == 2


async def test_a_variable_product_stays_variable_when_only_one_variant_is_left(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """Turning it back into a simple product would strand its variations."""
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    await publish(client, owner, product_id, store_id)
    for variant in variants[1:]:
        variant.is_enabled = False
    await db_session.flush()

    again = await publish(client, owner, product_id, store_id)

    assert again.status_code == 200, again.text
    [parent] = shop.products.values()
    assert parent["type"] == "variable"
    remote = by_sku(shop, parent["id"])
    assert [v["status"] for v in remote.values()].count("publish") == 1
    assert remote[f"dpv-{variants[0].id}"]["status"] == "publish"


# -- Price and stock push -------------------------------------------------------


async def switches(db_session: AsyncSession, store_id: str, *, price: bool, stock: bool) -> None:
    await db_session.execute(
        sa.update(Store)
        .where(Store.id == uuid.UUID(store_id))
        .values(pricing_sync_enabled=price, inventory_sync_enabled=stock)
    )


async def published_variable(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> tuple[uuid.UUID, list[ProductVariant], str, int]:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner)
    response = await publish(client, owner, product_id, store_id)
    assert response.status_code == 200, response.text
    set_tenant_id(uuid.UUID(str(owner["identity"]["tenant"]["id"])))
    [parent] = shop.products.values()
    shop.calls.clear()
    shop.writes.clear()
    return product_id, variants, store_id, parent["id"]


async def test_the_push_updates_each_variation_with_its_own_price_and_stock(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    product_id, variants, _, parent_id = await published_variable(client, db_session, shop)
    variants[0].sell_price, variants[0].stock_quantity = Decimal("10.99"), 1
    variants[2].sell_price, variants[2].stock_quantity = Decimal("11.49"), 0
    await db_session.flush()

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert (outcome.synced, outcome.failed) == (1, 0)
    assert [c for c in shop.calls if c[0] in ("POST", "PUT")] == [
        ("POST", f"/products/{parent_id}/variations/batch")
    ]
    remote = by_sku(shop, parent_id)
    first, last = remote[f"dpv-{variants[0].id}"], remote[f"dpv-{variants[2].id}"]
    assert (first["regular_price"], first["stock_quantity"]) == ("10.99", 1)
    assert (last["regular_price"], last["stock_quantity"]) == ("11.49", 0)

    again = await WooCommercePriceQuantitySync(db_session).push(product_id)
    assert again.synced == 1  # idempotent: the same absolute numbers again
    assert remote[f"dpv-{variants[0].id}"]["regular_price"] == "10.99"


async def test_price_sync_off_sends_only_stock_to_each_variation(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    product_id, variants, store_id, _ = await published_variable(client, db_session, shop)
    await switches(db_session, store_id, price=False, stock=True)
    variants[0].sell_price, variants[0].stock_quantity = Decimal("99.00"), 1
    await db_session.flush()

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert (outcome.synced, outcome.failed) == (1, 0)
    [batch] = shop.writes
    assert all(set(item) == {"id", "manage_stock", "stock_quantity"} for item in batch["update"])


async def test_stock_sync_off_sends_only_price_to_each_variation(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    product_id, variants, store_id, _ = await published_variable(client, db_session, shop)
    await switches(db_session, store_id, price=True, stock=False)
    variants[0].sell_price, variants[0].stock_quantity = Decimal("10.99"), 1
    await db_session.flush()

    await WooCommercePriceQuantitySync(db_session).push(product_id)

    [batch] = shop.writes
    assert all(set(item) == {"id", "regular_price"} for item in batch["update"])


async def test_both_switches_off_send_nothing_for_a_variable_product(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    product_id, variants, store_id, _ = await published_variable(client, db_session, shop)
    await switches(db_session, store_id, price=False, stock=False)
    variants[0].sell_price = Decimal("10.99")
    await db_session.flush()

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert (outcome.synced, outcome.failed) == (0, 0)
    assert shop.calls == []


async def test_a_variant_disabled_since_the_publish_stops_selling_at_once(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    product_id, variants, _, parent_id = await published_variable(client, db_session, shop)
    variants[0].is_enabled = False
    await db_session.flush()

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert (outcome.synced, outcome.failed) == (1, 0)
    assert by_sku(shop, parent_id)[f"dpv-{variants[0].id}"]["stock_quantity"] == 0
    assert by_sku(shop, parent_id)[f"dpv-{variants[2].id}"]["stock_quantity"] == 9


async def test_a_variant_enabled_since_the_publish_waits_for_the_next_publish(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    """The push changes numbers; only a publish creates a variation."""
    product_id, variants, _, parent_id = await published_variable(client, db_session, shop)
    db_session.add(
        ProductVariant(
            tenant_id=variants[0].tenant_id,
            product_id=product_id,
            external_variant_id="sku-9",
            label="Color: Blue / Size: L",
            sell_price=None,
            stock_quantity=2,
        )
    )
    await db_session.flush()

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert (outcome.synced, outcome.failed) == (1, 0)
    assert len(shop.variations[parent_id]) == 3
    assert "create" not in shop.writes[0]


async def test_a_variation_deleted_in_wordpress_is_recorded_on_the_listing(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    product_id, _, _, parent_id = await published_variable(client, db_session, shop)
    shop.variations[parent_id].pop(next(iter(shop.variations[parent_id])))

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert (outcome.synced, outcome.failed) == (0, 1)
    listing = await listing_for(db_session, product_id)
    assert listing.status is ListingSyncStatus.ERROR
    assert "Invalid ID" in (listing.last_error or "")


async def test_a_listed_variant_in_the_wrong_currency_sends_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    product_id, variants, _, _ = await published_variable(client, db_session, shop)
    variants[1].sell_price_currency = "USD"
    await db_session.flush()

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert outcome.failed == 1
    assert shop.calls == []
    assert "USD" in ((await listing_for(db_session, product_id)).last_error or "")


async def test_a_simple_listing_whose_draft_gained_variants_asks_for_a_publish(
    client: AsyncClient,
    db_session: AsyncSession,
    shop: FakeWoo,  # noqa: F811
) -> None:
    owner, store_id = await connected(client)
    product_id, variants = await variable_draft(db_session, owner, (("Size: S", "9.00", 3),))
    await publish(client, owner, product_id, store_id)
    set_tenant_id(variants[0].tenant_id)
    db_session.add(
        ProductVariant(
            tenant_id=variants[0].tenant_id,
            product_id=product_id,
            external_variant_id="sku-9",
            label="Size: L",
            sell_price=Decimal("9.50"),
            sell_price_currency="GBP",
            stock_quantity=1,
        )
    )
    await db_session.flush()
    shop.calls.clear()

    outcome = await WooCommercePriceQuantitySync(db_session).push(product_id)

    assert outcome.failed == 1 and shop.calls == []
    assert "Publish it to WooCommerce again" in (
        (await listing_for(db_session, product_id)).last_error or ""
    )
