"""Track E7 W2 — publishing a draft to WooCommerce, through the API.

Real Postgres (migrations). The WooCommerce store is a small in-memory fake
behind ``httpx.MockTransport`` that keeps products by id and answers SKU
searches, so retries and adoption behave as they would on a real site.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import set_tenant_id
from app.integrations.woocommerce import client as woo
from app.models.product import Product, ProductImage, ProductSource, ProductStatus
from app.models.shopify import StoreListing
from app.models.store import Store
from tests.integration.test_ebay_c1_api import auth_header, register, token_with_roles

pytestmark = pytest.mark.integration

CONNECT = "/api/v1/integrations/woocommerce/connect"
READINESS = "/api/v1/integrations/woocommerce/publish-readiness"
PUBLISH = "/api/v1/integrations/woocommerce/publish"


class FakeWoo:
    def __init__(self) -> None:
        self.products: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        #: The JSON body of every write, in order (what was actually sent).
        self.writes: list[dict[str, Any]] = []
        self.next_id = 100
        self.reject_writes: str | None = None
        #: Parent id -> variation id -> variation, as the v3
        #: ``/products/{id}/variations`` endpoints keep them.
        self.variations: dict[int, dict[int, dict[str, Any]]] = {}
        self.next_variation_id = 9000
        #: A variation SKU the store refuses inside an otherwise good batch.
        self.refuse_variation_sku: str | None = None
        #: Every image ``src`` the store had to download, in order. WordPress
        #: fetches each one inside the write; an image sent by media ``id``
        #: is not downloaded again.
        self.downloads: list[str] = []
        self.next_media_id = 500

    def _media(self, image: Any) -> Any:
        """The image as the store answers it: with the media id it has."""
        if not isinstance(image, dict) or "src" not in image:
            return image
        self.downloads.append(image["src"])
        self.next_media_id += 1
        return {**image, "id": self.next_media_id}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/wp-json/wc/v3")
        self.calls.append((request.method, path))
        if request.method in ("POST", "PUT") and request.content:
            self.writes.append(json.loads(request.content))
        if path == "/settings/general":
            return httpx.Response(200, json=[{"id": "woocommerce_currency", "value": "GBP"}])
        if path == "/products" and request.method == "GET":
            sku = request.url.params.get("sku")
            return httpx.Response(200, json=[p for p in self.products.values() if p["sku"] == sku])
        if request.method in ("POST", "PUT") and self.reject_writes:
            return httpx.Response(
                400, json={"code": "woocommerce_rest_invalid", "message": self.reject_writes}
            )
        if path == "/products" and request.method == "POST":
            body = json.loads(request.content)
            product = {
                **body,
                "id": self.next_id,
                "permalink": f"https://shop.example.com/p/{self.next_id}",
            }
            self.products[self.next_id] = product
            self.next_id += 1
            images = [self._media(image) for image in body.get("images") or []]
            return httpx.Response(201, json={**product, "images": images})
        if "/variations" in path:
            return self._variations(request, path)
        if path.startswith("/products/"):
            pid = int(path.rsplit("/", 1)[1])
            if pid not in self.products:
                return httpx.Response(
                    404,
                    json={"code": "woocommerce_rest_product_invalid_id", "message": "Invalid ID."},
                )
            if request.method == "PUT":
                self.products[pid].update(json.loads(request.content))
            return httpx.Response(200, json=self.products[pid])
        return httpx.Response(404, text="<html>no route</html>")

    def _variations(self, request: httpx.Request, path: str) -> httpx.Response:
        """The variations endpoints, as REST API v3 documents them: a paged
        list, and a batch that answers 200 with a per-object ``error``
        for each one it refused."""
        pid = int(path.split("/")[2])
        if pid not in self.products:
            return httpx.Response(
                404, json={"code": "woocommerce_rest_product_invalid_id", "message": "Invalid ID."}
            )
        kept = self.variations.setdefault(pid, {})
        if path.endswith("/variations") and request.method == "GET":
            per_page = int(request.url.params.get("per_page", "10"))
            page = int(request.url.params.get("page", "1"))
            rows = list(kept.values())[(page - 1) * per_page : page * per_page]
            return httpx.Response(200, json=rows)
        if path.endswith("/variations/batch") and request.method == "POST":
            body = json.loads(request.content)
            if sum(len(body.get(k) or []) for k in ("create", "update", "delete")) > 100:
                return httpx.Response(
                    413,
                    json={
                        "code": "woocommerce_rest_request_entity_too_large",
                        "message": "Too many.",
                    },
                )
            answer: dict[str, list[dict[str, Any]]] = {"create": [], "update": []}
            for item in body.get("create") or []:
                taken = any(v.get("sku") == item.get("sku") for v in kept.values())
                if taken or item.get("sku") == self.refuse_variation_sku:
                    answer["create"].append(
                        {
                            "id": 0,
                            "error": {
                                "code": "product_invalid_sku",
                                "message": "Invalid or duplicated SKU.",
                            },
                        }
                    )
                    continue
                variation = {**item, "id": self.next_variation_id}
                kept[self.next_variation_id] = variation
                self.next_variation_id += 1
                answered = dict(variation)
                if "image" in item:
                    answered["image"] = self._media(item["image"])
                answer["create"].append(answered)
            for item in body.get("update") or []:
                if item.get("id") not in kept:
                    answer["update"].append(
                        {
                            "id": item.get("id"),
                            "error": {
                                "code": "woocommerce_rest_product_variation_invalid_id",
                                "message": "Invalid ID.",
                            },
                        }
                    )
                    continue
                kept[item["id"]].update(item)
                answer["update"].append(kept[item["id"]])
            return httpx.Response(200, json=answer)
        return httpx.Response(404, text="<html>no route</html>")


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> FakeWoo:
    fake = FakeWoo()
    monkeypatch.setattr(woo, "_resolver", lambda _host: ["93.184.216.34"])
    monkeypatch.setattr(woo, "_transport", httpx.MockTransport(fake.handle))
    return fake


async def connected(client: AsyncClient) -> tuple[dict[str, Any], str]:
    owner = await register(client)
    response = await client.post(
        CONNECT,
        json={
            "name": "Corner Shop",
            "siteUrl": "https://shop.example.com",
            "consumerKey": "ck_" + "1" * 40,
            "consumerSecret": "cs_" + "2" * 40,
        },
        headers=auth_header(owner),
    )
    assert response.status_code == 201, response.text
    return owner, str(response.json()["id"])


async def draft(
    db_session: AsyncSession, owner: dict[str, Any], *, currency: str = "GBP", stock: int = 7
) -> uuid.UUID:
    tenant_id = uuid.UUID(str(owner["identity"]["tenant"]["id"]))
    set_tenant_id(tenant_id)
    product = Product(
        tenant_id=tenant_id,
        source=ProductSource.MANUAL,
        external_id=f"w2-{uuid.uuid4().hex[:10]}",
        title="Red ceramic mug, 350 ml",
        description="<p>A sturdy mug.</p>",
        status=ProductStatus.DRAFT,
        sell_price=Decimal("12.50"),
        currency=currency,
        stock_quantity=stock,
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
    await db_session.flush()
    return product.id


async def test_publish_creates_a_simple_product_and_records_the_listing(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    body = {"productId": str(product_id), "storeId": store_id}

    ready = await client.post(READINESS, json=body, headers=auth_header(owner))
    assert ready.json()["canPublish"] is True, ready.text

    response = await client.post(PUBLISH, json=body, headers=auth_header(owner))
    assert response.status_code == 200, response.text
    assert response.json()["updated"] is False
    [remote] = shop.products.values()
    assert remote["type"] == "simple"
    assert remote["sku"] == f"dp-{product_id}"
    assert remote["regular_price"] == "12.50"
    assert remote["stock_quantity"] == 7 and remote["manage_stock"] is True
    assert remote["images"] == [{"src": "https://cdn.example/mug.jpg"}]

    listing = await db_session.scalar(
        sa.select(StoreListing).where(StoreListing.product_id == product_id)
    )
    assert listing is not None and listing.external_product_id == str(remote["id"])


async def test_a_second_publish_updates_and_never_resends_images(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    body = {"productId": str(product_id), "storeId": store_id}
    await client.post(PUBLISH, json=body, headers=auth_header(owner))
    shop.calls.clear()
    again = await client.post(PUBLISH, json=body, headers=auth_header(owner))
    assert again.json()["updated"] is True
    assert len(shop.products) == 1
    writes = [c for c in shop.calls if c[0] in ("POST", "PUT")]
    assert writes == [("PUT", f"/products/{next(iter(shop.products))}")]


async def test_a_lost_response_is_adopted_by_sku_not_duplicated(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    # The store already has the product (a first attempt whose answer was lost).
    shop.products[55] = {"id": 55, "sku": f"dp-{product_id}", "status": "publish"}
    response = await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id},
        headers=auth_header(owner),
    )
    assert response.json()["externalProductId"] == "55"
    assert list(shop.products) == [55]


async def test_a_product_deleted_in_wordpress_is_recreated(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    body = {"productId": str(product_id), "storeId": store_id}
    await client.post(PUBLISH, json=body, headers=auth_header(owner))
    shop.products.clear()
    again = await client.post(PUBLISH, json=body, headers=auth_header(owner))
    assert again.status_code == 200, again.text
    assert len(shop.products) == 1


async def test_readiness_blocks_a_wrong_currency_and_no_stock_before_any_write(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner, currency="USD", stock=0)
    body = {"productId": str(product_id), "storeId": store_id}
    ready = await client.post(READINESS, json=body, headers=auth_header(owner))
    codes = {b["code"] for b in ready.json()["blockers"]}
    assert {"selling_currency_mismatch", "quantity_missing"} <= codes
    refused = await client.post(PUBLISH, json=body, headers=auth_header(owner))
    assert refused.status_code in (409, 422)
    assert shop.products == {}


async def test_the_stores_refusal_reaches_the_merchant(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    shop.reject_writes = "Invalid or duplicated SKU."
    response = await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id},
        headers=auth_header(owner),
    )
    assert response.status_code == 422
    assert response.json()["code"] == "woocommerce_rejected"
    assert "duplicated SKU" in response.json()["message"]


async def test_an_unverified_or_disconnected_store_cannot_publish(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    await client.post(
        f"/api/v1/integrations/woocommerce/stores/{store_id}/disconnect", headers=auth_header(owner)
    )
    body = {"productId": str(product_id), "storeId": store_id}
    ready = await client.post(READINESS, json=body, headers=auth_header(owner))
    assert "store_disconnected" in {b["code"] for b in ready.json()["blockers"]}

    # Keys recorded through the generic store endpoint were never verified.
    await db_session.execute(
        sa.update(Store)
        .where(Store.id == uuid.UUID(store_id))
        .values(status="connected", encrypted_credentials="x", currency_last_synced_at=None)
    )
    ready = await client.post(READINESS, json=body, headers=auth_header(owner))
    assert "store_disconnected" in {b["code"] for b in ready.json()["blockers"]}


async def test_a_member_may_not_publish(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    response = await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id},
        headers=token_with_roles(owner, "member"),
    )
    assert response.status_code == 403
    assert shop.products == {}


# --- Publishing as a WooCommerce draft --------------------------------------


async def test_as_draft_creates_a_woocommerce_draft_and_records_it_as_not_live(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)

    response = await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id, "asDraft": True},
        headers=auth_header(owner),
    )

    assert response.status_code == 200, response.text
    [remote] = shop.products.values()
    assert remote["status"] == "draft"
    assert remote["regular_price"] == "12.50" and remote["stock_quantity"] == 7
    body = response.json()
    assert body["message"] == f"Saved to WooCommerce as draft product {remote['id']}."
    assert body["onlineStorePublished"] is False
    # A draft's permalink only works for a signed-in WordPress user, so it is
    # not handed out as a shop link; the edit screen is.
    assert body["storefrontUrl"] is None
    assert body["adminUrl"] == (
        f"https://shop.example.com/wp-admin/post.php?post={remote['id']}&action=edit"
    )
    listing = await db_session.scalar(
        sa.select(StoreListing).where(StoreListing.product_id == product_id)
    )
    assert listing is not None
    assert listing.online_store_published is False
    assert listing.published_at is None and listing.storefront_url is None


async def test_the_default_still_publishes_live(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)

    response = await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id},
        headers=auth_header(owner),
    )

    [remote] = shop.products.values()
    assert remote["status"] == "publish"
    body = response.json()
    assert body["message"] == f"Published to WooCommerce product {remote['id']}."
    assert body["onlineStorePublished"] is True
    assert body["storefrontUrl"] == remote["permalink"]
    listing = await db_session.scalar(
        sa.select(StoreListing).where(StoreListing.product_id == product_id)
    )
    assert listing is not None and listing.published_at is not None


async def test_a_draft_rerun_does_not_duplicate_and_does_not_touch_the_status(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    """At-least-once delivery: the batch task can run twice. The second run
    updates the same product, and a product the merchant published in
    WordPress in between stays published."""
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    body = {"productId": str(product_id), "storeId": store_id, "asDraft": True}
    await client.post(PUBLISH, json=body, headers=auth_header(owner))
    [remote] = shop.products.values()
    remote["status"] = "publish"  # the merchant reviewed it and put it live
    shop.writes.clear()

    again = await client.post(PUBLISH, json=body, headers=auth_header(owner))

    assert again.status_code == 200, again.text
    assert len(shop.products) == 1
    [update] = shop.writes
    assert "status" not in update and "images" not in update
    assert remote["status"] == "publish"
    # The record follows what the store says, not what was asked.
    assert again.json()["onlineStorePublished"] is True


async def test_a_lost_draft_response_is_adopted_by_sku(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    shop.products[55] = {"id": 55, "sku": f"dp-{product_id}", "status": "draft"}

    response = await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id, "asDraft": True},
        headers=auth_header(owner),
    )

    assert response.json()["externalProductId"] == "55"
    assert list(shop.products) == [55]
    assert response.json()["onlineStorePublished"] is False


async def test_publishing_a_draft_listing_live_later_marks_it_live(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo
) -> None:
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    body = {"productId": str(product_id), "storeId": store_id}
    await client.post(PUBLISH, json={**body, "asDraft": True}, headers=auth_header(owner))

    live = await client.post(PUBLISH, json=body, headers=auth_header(owner))

    [remote] = shop.products.values()
    assert remote["status"] == "publish"
    assert live.json()["onlineStorePublished"] is True
    listing = await db_session.scalar(
        sa.select(StoreListing)
        .where(StoreListing.product_id == product_id)
        .execution_options(populate_existing=True)
    )
    assert listing is not None and listing.published_at is not None
    assert listing.storefront_url == remote["permalink"]


async def test_a_status_the_store_chose_itself_is_recorded_honestly(
    client: AsyncClient, db_session: AsyncSession, shop: FakeWoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key whose WordPress user may not publish gets ``pending`` back."""
    owner, store_id = await connected(client)
    product_id = await draft(db_session, owner)
    original = shop.handle

    def pending(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.method == "POST" and request.url.path.endswith("/products"):
            created = json.loads(response.content)
            created["status"] = "pending"
            shop.products[created["id"]]["status"] = "pending"
            return httpx.Response(201, json=created)
        return response

    monkeypatch.setattr(woo, "_transport", httpx.MockTransport(pending))

    response = await client.post(
        PUBLISH,
        json={"productId": str(product_id), "storeId": store_id},
        headers=auth_header(owner),
    )

    assert response.status_code == 200, response.text
    assert response.json()["onlineStorePublished"] is False
    assert "pending" in response.json()["message"]
