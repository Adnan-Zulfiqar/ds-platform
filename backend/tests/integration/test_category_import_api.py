"""Category batch import through the API and the background task.

Real Postgres (migrations). AliExpress is a handler behind the mocked
transport; the WooCommerce store is the in-memory fake from the publish
tests. **The category search answer is a hand-written fixture**, so these
tests show how the platform behaves given that answer, not that AliExpress
gives it.

The task is driven through its coroutine (``_process_batch``) on the test's
own loop, with ``transaction()`` redirected to savepoints on the test
session, so each of a product's transactions really commits or rolls back on
its own. Celery's synchronous entry point and the broker are not exercised
here; the registration and the after-commit queueing have unit tests.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import sqlalchemy as sa
from fakeredis import aioredis as fake_aioredis
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import set_tenant_id
from app.integrations.aliexpress import service as service_module
from app.integrations.aliexpress.exceptions import AliExpressRateLimitError
from app.integrations.woocommerce import client as woo
from app.models.category_import import CategoryImportItem
from app.models.product import Product, ProductVariant
from app.models.shopify import StoreListing
from app.services import product_import as import_module
from app.tasks import category_import as tasks
from tests.integration.test_ebay_c1_api import token_with_roles
from tests.integration.test_products import (
    PRODUCT_PAYLOAD,
    auth_header,
    connect_aliexpress,
    patch_aliexpress,
    register,
)
from tests.integration.test_woocommerce_publish import FakeWoo

pytestmark = pytest.mark.integration

BASE = "/api/v1/products/category-import"
WOO_CONNECT = "/api/v1/integrations/woocommerce/connect"
RULES = "/api/v1/global-rules"

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "aliexpress"
SEARCH_PAYLOAD = json.loads((FIXTURES / "text_search_documented.json").read_text("utf-8"))
CATEGORY_PAYLOAD = json.loads((FIXTURES / "category_live.json").read_text("utf-8"))
FEEDNAMES_PAYLOAD = json.loads((FIXTURES / "feednames.json").read_text("utf-8"))
FEED_PAYLOAD = json.loads((FIXTURES / "feed_working.json").read_text("utf-8"))

ONE_VARIANT = "1005006000000001"
MANY_VARIANTS = "1005006000000002"
GONE = "1005006000000003"


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> fake_aioredis.FakeRedis:
    redis = fake_aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(service_module, "get_redis", lambda _purpose: redis)
    return redis


@pytest.fixture(autouse=True)
def _allow_outbound(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.rate_limiter import RateLimitDecision

    async def _allow(self: Any, tenant_id: str) -> RateLimitDecision:
        return RateLimitDecision(allowed=True, remaining=99, retry_after_seconds=0)

    monkeypatch.setattr("app.integrations.rate_limiter.OutboundRateLimiter.acquire", _allow)


class UsdWoo(FakeWoo):
    """The publish tests' store, trading in USD like the supplier fixture, so
    a draft's price is in the store's currency without an FX step."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/settings/general"):
            self.calls.append((request.method, "/settings/general"))
            return httpx.Response(200, json=[{"id": "woocommerce_currency", "value": "USD"}])
        return super().handle(request)


@pytest.fixture
def shop(monkeypatch: pytest.MonkeyPatch) -> UsdWoo:
    fake = UsdWoo()
    monkeypatch.setattr(woo, "_resolver", lambda _host: ["93.184.216.34"])
    monkeypatch.setattr(woo, "_transport", httpx.MockTransport(fake.handle))
    return fake


def paged_catalogue(
    total: int,
    *,
    needs_keyword: bool = False,
    short_pages: frozenset[int] = frozenset(),
    shifted_pages: frozenset[int] = frozenset(),
) -> Any:
    """A category search that pages the way the live one was measured to
    (2026-12-18): at most 20 products per page whatever ``pageSize`` asks
    for, ``pageIndex`` counting those pages. With ``needs_keyword`` a search
    by category alone is refused with ``RECOMMEND_ERROR``, as Pet Products
    was."""

    def answer(params: dict[str, str]) -> dict[str, Any]:
        if needs_keyword and not params.get("keyWord"):
            return {"aliexpress_ds_text_search_response": {"code": "RECOMMEND_ERROR"}}
        size = min(int(params["pageSize"]), 20)
        first = (int(params["pageIndex"]) - 1) * size
        # Live, a full page sometimes answers one short (page 4 gave 19).
        end = min(first + size, total) - (1 if int(params["pageIndex"]) in short_pages else 0)
        # Live, results shift between requests: a page can start with the
        # previous page's last product.
        if int(params["pageIndex"]) in shifted_pages:
            first -= 1
            end -= 1
        return {
            "aliexpress_ds_text_search_response": {
                "code": "00",
                "data": {
                    "totalCount": total,
                    "products": {
                        "selection_search_product": [
                            {"itemId": str(1005007000000000 + n), "title": f"Item {n}"}
                            for n in range(first, end)
                        ]
                    },
                },
            }
        }

    return answer


def documented_first_page(params: dict[str, str]) -> dict[str, Any]:
    """The hand-written fixture as page 1, and nothing after it. Answering the
    same fixture for every page would read as one product repeated, since a
    short page no longer ends the category (its ``totalCount`` does)."""
    if params.get("pageIndex", "1") == "1":
        return SEARCH_PAYLOAD
    return {"aliexpress_ds_text_search_response": {"code": "00", "data": {"products": {}}}}


def catalogue_id(n: int) -> str:
    return str(1005007000000000 + n)


class Supplier:
    """AliExpress, as far as these tests need it."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self.search: Any = documented_first_page
        #: While true, every product request is refused for quota. The body is
        #: hand-written: the code is the one production answered
        #: (2026-12-23), but no real ``AppApiCallLimit`` response was captured.
        self.out_of_quota = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if "/auth/token" in str(request.url):
            return httpx.Response(
                200, json={"access_token": "t", "refresh_token": "r", "expires_in": 86400}
            )
        params = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        self.calls.append(params)
        method = params.get("method", "")
        if method == "aliexpress.ds.category.get":
            return httpx.Response(200, json=CATEGORY_PAYLOAD)
        if method == "aliexpress.ds.feedname.get":
            return httpx.Response(200, json=FEEDNAMES_PAYLOAD)
        if method == "aliexpress.ds.recommend.feed.get":
            return httpx.Response(200, json=FEED_PAYLOAD)
        if method == "aliexpress.ds.text.search":
            if callable(self.search):
                return httpx.Response(200, json=self.search(params))
            return httpx.Response(200, json=self.search)
        if method == "aliexpress.ds.product.get":
            return self._product(params.get("product_id", ""))
        return httpx.Response(200, json={"error_response": {"code": "InvalidApiPath"}})

    def _product(self, product_id: str) -> httpx.Response:
        if self.out_of_quota:
            return httpx.Response(
                200,
                json={"error_response": {"type": "ISV", "code": "AppApiCallLimit"}},
            )
        if product_id == GONE:
            return httpx.Response(
                200,
                json={
                    "aliexpress_ds_product_get_response": {
                        "rsp_code": 605,
                        "rsp_msg": "ITEM_ID_NOT_FOUND",
                    }
                },
            )
        payload = copy.deepcopy(PRODUCT_PAYLOAD)
        result = payload["aliexpress_ds_product_get_response"]["result"]
        result["ae_item_base_info_dto"]["product_id"] = product_id
        if product_id != MANY_VARIANTS:
            skus = result["ae_item_sku_info_dtos"]["ae_item_sku_info_d_t_o"]
            result["ae_item_sku_info_dtos"]["ae_item_sku_info_d_t_o"] = skus[:1]
        return httpx.Response(200, json=payload)

    def methods(self) -> list[str]:
        return [call.get("method", "") for call in self.calls]


@pytest.fixture
def supplier(monkeypatch: pytest.MonkeyPatch, shop: UsdWoo) -> Supplier:
    """``patch_aliexpress`` replaces ``httpx.AsyncClient`` itself, so the
    WooCommerce client's requests arrive at the same handler and are passed
    on to the store by path."""
    fake = Supplier()

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/wp-json/"):
            return shop.handle(request)
        return fake.handle(request)

    patch_aliexpress(monkeypatch, route)
    return fake


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Stands in for the broker."""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(tasks.run_category_import, "delay", lambda *args: calls.append(args))
    return calls


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession) -> None:
    """Give the task's transactions a savepoint each on the test session."""

    @asynccontextmanager
    async def savepoint() -> AsyncIterator[AsyncSession]:
        async with db_session.begin_nested():
            yield db_session

    monkeypatch.setattr(tasks, "transaction", savepoint)


DRAFT_PRICE = Decimal("7.95")


def priced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for an import that leaves the draft with a selling price.

    ``aliexpress.ds.product.get`` carries no freight quote, and a pricing
    rule refuses to price without one unless the merchant turned on
    "treat unknown shipping as zero". The tests of the *upload* leg are
    not about that choice, so they give every imported variant a price in
    the store's currency here, in place of the rule step, and change
    nothing else about the import. ``TestWithoutAFreightQuote`` runs the
    real step both ways, with no stand-in.
    """

    async def price(self: Any, product: Product) -> None:
        for variant in await self.variants.list_for_product(product.id):
            variant.sell_price = DRAFT_PRICE
            variant.sell_price_currency = "USD"
        product.sell_price = DRAFT_PRICE
        await self.session.flush()

    monkeypatch.setattr(import_module.ProductImportService, "_apply_global_rules", price)


async def workspace(
    client: AsyncClient, *, pricing_rule: bool = True, assume_zero_shipping: bool = False
) -> tuple[dict[str, Any], dict[str, str], str]:
    owner = await register(client)
    headers = auth_header(owner)
    await connect_aliexpress(client, headers)
    response = await client.post(
        WOO_CONNECT,
        json={
            "name": "Corner Shop",
            "siteUrl": "https://shop.example.com",
            "consumerKey": "ck_" + "1" * 40,
            "consumerSecret": "cs_" + "2" * 40,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    if pricing_rule:
        rule = await client.post(
            f"{RULES}/pricing",
            json={
                "name": "Half again",
                "scope": "global",
                "strategy": "percentage_markup",
                "markupPercent": "50",
                "assumeZeroShippingWhenUnknown": assume_zero_shipping,
            },
            headers=headers,
        )
        assert rule.status_code == 201, rule.text
    return owner, headers, str(response.json()["id"])


def tenant_of(owner: dict[str, Any]) -> uuid.UUID:
    return uuid.UUID(str(owner["identity"]["tenant"]["id"]))


async def start(
    client: AsyncClient, headers: dict[str, str], store_id: str, *external_ids: str
) -> dict[str, Any]:
    response = await client.post(
        f"{BASE}/batches",
        json={
            "storeId": store_id,
            "items": [{"externalId": eid, "title": f"Listed {eid}"} for eid in external_ids],
        },
        headers=headers,
    )
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


async def run(owner: dict[str, Any], batch_id: str) -> dict[str, Any]:
    result = await tasks._process_batch(tenant_of(owner), uuid.UUID(batch_id))
    # The task clears the tenant when it finishes, as it must in a worker.
    set_tenant_id(tenant_of(owner))
    return result


async def progress(client: AsyncClient, headers: dict[str, str], batch_id: str) -> dict[str, Any]:
    response = await client.get(f"{BASE}/batches/{batch_id}", headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def by_id(batch: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["externalId"]: item for item in batch["items"]}


async def quiet_for(
    db_session: AsyncSession, batch_id: str, *, minutes: int, created_hours_ago: int = 0
) -> None:
    """Make a batch look as if nothing has touched it for ``minutes``. The
    database writes ``updated_at`` itself, so a test cannot wait for it."""
    await db_session.execute(
        sa.update(CategoryImportItem)
        .where(CategoryImportItem.batch_id == uuid.UUID(batch_id))
        .values(
            updated_at=sa.func.now() - sa.func.make_interval(0, 0, 0, 0, 0, minutes),
            created_at=sa.func.now() - sa.func.make_interval(0, 0, 0, 0, created_hours_ago),
        )
    )
    await db_session.flush()


async def forget_the_first_queueing(
    db_session: AsyncSession, queued: list[tuple[str, str]]
) -> None:
    """Starting a batch queues its task when the request commits. Here
    nothing commits until a task's first savepoint is released, so that
    first queueing would show up in the middle of whatever runs next. Let it
    happen now, then drop it: these tests are about what is queued *again*."""
    async with db_session.begin_nested():
        pass
    queued.clear()


async def sweep(owner: dict[str, Any]) -> dict[str, int]:
    result = await tasks._sweep_tenant(tenant_of(owner))
    set_tenant_id(tenant_of(owner))
    return result


async def set_rows(db_session: AsyncSession, external_id: str, **values: Any) -> None:
    await db_session.execute(
        sa.update(CategoryImportItem)
        .where(CategoryImportItem.external_id == external_id)
        .values(**values)
    )
    await db_session.flush()


# -- Browsing ---------------------------------------------------------------


async def test_categories_are_listed_with_their_parents(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, _store = await workspace(client)

    response = await client.get(f"{BASE}/categories", headers=headers)

    assert response.status_code == 200, response.text
    rows = response.json()
    assert {"id": 2, "name": "Food", "parentId": None} in rows
    assert {"id": 200183144, "name": "Canned Food1", "parentId": 2} in rows


async def test_a_category_page_reads_the_documented_fields(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, store_id = await workspace(client)

    response = await client.get(
        f"{BASE}/products",
        params={"storeId": store_id, "categoryId": 200183144},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "category"
    assert [item["externalId"] for item in body["items"]] == [ONE_VARIANT, MANY_VARIANTS, GONE]
    assert body["items"][0]["orders"] == 1000
    assert body["items"][0]["alreadyUploaded"] is False

    sent, *_later = [c for c in supplier.calls if c.get("method") == "aliexpress.ds.text.search"]
    assert sent["categoryId"] == "200183144"
    # Without sortBy the gateway answered NGSELECTION_SEARCH_ERROR (Phase 3.7).
    assert sent["sortBy"]
    assert sent["currency"] == "USD"


async def test_a_category_page_is_25_products_cut_from_aliexpresss_pages_of_20(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, store_id = await workspace(client)
    supplier.search = paged_catalogue(61)

    response = await client.get(
        f"{BASE}/products",
        params={"storeId": store_id, "categoryId": 200183144, "page": 2},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["page"] == 2 and body["pageSize"] == 25
    assert [item["externalId"] for item in body["items"]] == [
        catalogue_id(n) for n in range(25, 50)
    ]
    assert body["hasNext"] is True  # 61 in total: a third page follows
    sent = [c for c in supplier.calls if c.get("method") == "aliexpress.ds.text.search"]
    assert [(c["pageIndex"], c["pageSize"]) for c in sent] == [("2", "20"), ("3", "20")]


async def test_consecutive_pages_neither_skip_nor_repeat_a_product(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, store_id = await workspace(client)
    supplier.search = paged_catalogue(61)

    seen: list[str] = []
    for page in (1, 2, 3):
        response = await client.get(
            f"{BASE}/products",
            params={"storeId": store_id, "categoryId": 2, "page": page},
            headers=headers,
        )
        seen += [item["externalId"] for item in response.json()["items"]]

    assert seen == [catalogue_id(n) for n in range(61)]
    assert response.json()["hasNext"] is False


async def test_a_short_aliexpress_page_does_not_end_the_category(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    """Live 2026-12-18: page 4 of Pet Products answered 19, and the page of
    25 built on it stopped after 4 products."""
    _owner, headers, store_id = await workspace(client)
    supplier.search = paged_catalogue(200, short_pages=frozenset({4}))

    response = await client.get(
        f"{BASE}/products",
        params={"storeId": store_id, "categoryId": 2, "page": 4},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    ids = [item["externalId"] for item in body["items"]]
    assert len(ids) == 25 and len(set(ids)) == 25, "later AliExpress pages fill the page"
    assert body["hasNext"] is True


async def test_a_product_repeated_across_aliexpress_pages_is_listed_once(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    """Production 2026-12-18: a page of 25 held one product twice, and
    starting it failed on the one-row-per-product rule."""
    _owner, headers, store_id = await workspace(client)
    supplier.search = paged_catalogue(200, shifted_pages=frozenset({2}))

    response = await client.get(
        f"{BASE}/products", params={"storeId": store_id, "categoryId": 2}, headers=headers
    )

    ids = [item["externalId"] for item in response.json()["items"]]
    assert len(ids) == 25 and len(set(ids)) == 25


async def test_a_top_level_category_is_searched_by_its_name_when_aliexpress_asks(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    """Live 2026-12-18: Pet Products alone answered RECOMMEND_ERROR; with
    its name as the keyword it answered 5,286 products."""
    _owner, headers, store_id = await workspace(client)
    supplier.search = paged_catalogue(30, needs_keyword=True)

    response = await client.get(
        f"{BASE}/products",
        params={"storeId": store_id, "categoryId": 2, "page": 1},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 25
    searched = [c for c in supplier.calls if c.get("method") == "aliexpress.ds.text.search"]
    assert "keyWord" not in searched[0]
    assert {c.get("keyWord") for c in searched[1:]} == {"Food"}


async def test_the_last_page_has_no_next(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, store_id = await workspace(client)
    response = await client.get(
        f"{BASE}/products",
        params={"storeId": store_id, "categoryId": 2, "page": 3},
        headers=headers,
    )
    assert response.json()["hasNext"] is False


async def test_a_product_the_workspace_has_is_marked_already_uploaded(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, store_id = await workspace(client)
    imported = await client.post(
        "/api/v1/products/import", json={"externalId": MANY_VARIANTS}, headers=headers
    )
    assert imported.status_code == 201, imported.text

    response = await client.get(
        f"{BASE}/products", params={"storeId": store_id, "categoryId": 2}, headers=headers
    )

    items = {item["externalId"]: item for item in response.json()["items"]}
    assert items[MANY_VARIANTS]["alreadyUploaded"] is True
    assert items[MANY_VARIANTS]["productId"] == imported.json()["id"]
    assert items[ONE_VARIANT]["alreadyUploaded"] is False


async def test_another_workspaces_import_does_not_mark_this_one(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _other, other_headers, _other_store = await workspace(client)
    imported = await client.post(
        "/api/v1/products/import", json={"externalId": ONE_VARIANT}, headers=other_headers
    )
    assert imported.status_code == 201, imported.text

    _owner, headers, store_id = await workspace(client)
    response = await client.get(
        f"{BASE}/products", params={"storeId": store_id, "categoryId": 2}, headers=headers
    )

    assert all(item["alreadyUploaded"] is False for item in response.json()["items"])


@pytest.mark.parametrize(
    "answer",
    [
        {"error_response": {"code": "NGSELECTION_SEARCH_ERROR", "msg": "search error"}},
        {"aliexpress_ds_text_search_response": {"rsp_code": "NGSELECTION_SEARCH_ERROR"}},
    ],
)
async def test_a_refused_search_is_reported_as_unavailable_not_as_an_empty_category(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo, answer: dict[str, Any]
) -> None:
    _owner, headers, store_id = await workspace(client)
    supplier.search = answer

    response = await client.get(
        f"{BASE}/products", params={"storeId": store_id, "categoryId": 2}, headers=headers
    )

    assert response.status_code == 503, response.text
    error = response.json()
    assert error["code"] == "aliexpress_category_search_unavailable"
    assert "feed" in error["message"]
    assert "search error" not in response.text


async def test_a_feed_is_listed_through_the_same_endpoint(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, store_id = await workspace(client)

    feeds = await client.get(f"{BASE}/feeds", headers=headers)
    assert feeds.status_code == 200 and "AEB_ ComputerAccessories_EG" in feeds.json()

    response = await client.get(
        f"{BASE}/products",
        params={"storeId": store_id, "feedName": "AEB_ ComputerAccessories_EG"},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "feed"
    assert len(body["items"]) == 5 and body["hasNext"] is False
    [sent] = [c for c in supplier.calls if c.get("method") == "aliexpress.ds.recommend.feed.get"]
    assert sent["page_size"] == "25"


async def test_a_category_and_a_feed_together_or_neither_is_refused(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo
) -> None:
    _owner, headers, store_id = await workspace(client)
    neither = await client.get(f"{BASE}/products", params={"storeId": store_id}, headers=headers)
    both = await client.get(
        f"{BASE}/products",
        params={"storeId": store_id, "categoryId": 2, "feedName": "x"},
        headers=headers,
    )
    assert neither.status_code == 422 and both.status_code == 422
    assert "aliexpress.ds.text.search" not in supplier.methods()


# -- Starting ---------------------------------------------------------------


async def test_starting_records_the_choices_and_imports_nothing_yet(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
) -> None:
    _owner, headers, store_id = await workspace(client)

    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS)

    assert batch["total"] == 2 and batch["completed"] == 0 and batch["finished"] is False
    assert [item["state"] for item in batch["items"]] == ["queued", "queued"]
    assert "aliexpress.ds.product.get" not in supplier.methods()
    assert shop.products == {}


async def test_more_than_25_products_are_refused(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo, queued: list[tuple[str, str]]
) -> None:
    _owner, headers, store_id = await workspace(client)
    response = await client.post(
        f"{BASE}/batches",
        json={
            "storeId": store_id,
            "items": [{"externalId": str(1005006000000100 + n)} for n in range(26)],
        },
        headers=headers,
    )
    assert response.status_code == 422, response.text


async def test_a_member_cannot_start_an_upload(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo, queued: list[tuple[str, str]]
) -> None:
    owner, _headers, store_id = await workspace(client)
    response = await client.post(
        f"{BASE}/batches",
        json={"storeId": store_id, "items": [{"externalId": ONE_VARIANT}]},
        headers=token_with_roles(owner, "member"),
    )
    assert response.status_code == 403, response.text


async def test_starting_requires_authentication(client: AsyncClient) -> None:
    response = await client.post(
        f"{BASE}/batches",
        json={"storeId": str(uuid.uuid4()), "items": [{"externalId": ONE_VARIANT}]},
    )
    assert response.status_code == 401


async def test_another_workspaces_store_is_not_found(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
) -> None:
    _other, _other_headers, other_store = await workspace(client)
    _owner, headers, _store = await workspace(client)

    started = await client.post(
        f"{BASE}/batches",
        json={"storeId": other_store, "items": [{"externalId": ONE_VARIANT}]},
        headers=headers,
    )
    browsed = await client.get(
        f"{BASE}/products", params={"storeId": other_store, "categoryId": 2}, headers=headers
    )

    assert started.status_code == 404 and browsed.status_code == 404
    assert await db_session.scalar(sa.select(sa.func.count(CategoryImportItem.id))) == 0


async def test_another_workspaces_batch_is_not_found(
    client: AsyncClient, supplier: Supplier, shop: UsdWoo, queued: list[tuple[str, str]]
) -> None:
    _other, other_headers, other_store = await workspace(client)
    batch = await start(client, other_headers, other_store, ONE_VARIANT)
    _owner, headers, _store = await workspace(client)

    response = await client.get(f"{BASE}/batches/{batch['batchId']}", headers=headers)

    assert response.status_code == 404


async def test_a_product_already_in_the_workspace_is_skipped_not_imported_again(
    client: AsyncClient,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
) -> None:
    owner, headers, store_id = await workspace(client)
    imported = await client.post(
        "/api/v1/products/import", json={"externalId": ONE_VARIANT}, headers=headers
    )
    assert imported.status_code == 201, imported.text
    supplier.calls.clear()

    batch = await start(client, headers, store_id, ONE_VARIANT)
    await run(owner, batch["batchId"])

    after = await progress(client, headers, batch["batchId"])
    assert after["finished"] is True
    assert after["items"][0]["state"] == "skipped"
    assert after["items"][0]["productId"] == imported.json()["id"]
    assert "aliexpress.ds.product.get" not in supplier.methods()
    assert shop.products == {}


# -- The task ---------------------------------------------------------------


async def test_a_batch_uploads_what_it_can_and_says_why_for_the_rest(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS, GONE)

    await run(owner, batch["batchId"])

    after = await progress(client, headers, batch["batchId"])
    assert after["finished"] is True and after["completed"] == 3
    items = by_id(after)

    uploaded = items[ONE_VARIANT]
    assert uploaded["state"] == "uploaded", uploaded
    remote = shop.products[int(uploaded["storeProductId"])]
    assert remote["status"] == "draft" and remote["type"] == "simple"
    assert uploaded["storeProductId"] == str(remote["id"])
    assert uploaded["adminUrl"] == (
        f"https://shop.example.com/wp-admin/post.php?post={remote['id']}&action=edit"
    )
    assert Decimal(remote["regular_price"]) == DRAFT_PRICE

    # Twelve SKUs: a variable product, one variation each, still a draft.
    several = items[MANY_VARIANTS]
    assert several["state"] == "uploaded", several
    parent = shop.products[int(several["storeProductId"])]
    assert parent["type"] == "variable" and parent["status"] == "draft"
    variations = list(shop.variations[parent["id"]].values())
    assert len(variations) == 12
    assert {Decimal(v["regular_price"]) for v in variations} == {DRAFT_PRICE}
    assert len({tuple((a["name"], a["option"]) for a in v["attributes"]) for v in variations}) == 12
    assert await db_session.get(Product, uuid.UUID(several["productId"])) is not None

    failed = items[GONE]
    assert failed["state"] == "failed"
    assert failed["errorCode"] == "aliexpress_product_unavailable"
    assert failed["productId"] is None

    listing = await db_session.scalar(
        sa.select(StoreListing).where(StoreListing.product_id == uuid.UUID(uploaded["productId"]))
    )
    assert listing is not None and listing.online_store_published is False


async def test_running_the_task_twice_creates_nothing_twice(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS)
    await run(owner, batch["batchId"])
    before = await progress(client, headers, batch["batchId"])
    supplier.calls.clear()
    shop.calls.clear()

    again = await run(owner, batch["batchId"])

    assert again["processed"] == 0
    assert supplier.calls == [] and shop.calls == []
    assert len(shop.products) == 2
    assert sorted(len(v) for v in shop.variations.values()) == [12]
    assert await progress(client, headers, batch["batchId"]) == before


async def test_a_product_left_mid_way_by_a_dead_worker_is_never_sent_a_second_time_unasked(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first delivery created the WooCommerce product and died before
    recording it. Nothing here knows whether the store has the product, so
    neither the redelivered task nor the sweep sends it again. The merchant
    is told, and sending the draft by hand adopts the store's product."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT)
    await run(owner, batch["batchId"])
    assert len(shop.products) == 1

    # Put the row back to where a worker that died mid-upload leaves it.
    await db_session.execute(
        sa.update(CategoryImportItem).values(
            state="processing", store_product_id=None, admin_url=None, finished_at=None
        )
    )
    await db_session.flush()
    shop.calls.clear()
    queued.clear()

    # The redelivered task leaves it alone.
    again = await run(owner, batch["batchId"])
    assert again["processed"] == 0 and shop.calls == []

    # So does the sweep while the batch could still have a task alive.
    await quiet_for(db_session, batch["batchId"], minutes=29)
    assert (await sweep(owner))["needs_attention"] == 0
    assert (await progress(client, headers, batch["batchId"]))["items"][0]["state"] == "processing"

    await quiet_for(db_session, batch["batchId"], minutes=31)
    assert await sweep(owner) == {"requeued": 0, "resumed": 0, "needs_attention": 1, "failed": 0}

    item = (await progress(client, headers, batch["batchId"]))["items"][0]
    assert item["state"] == "needs_attention"
    assert item["errorCode"] == "upload_interrupted"
    assert "may or may not have this product" in item["errorMessage"]
    assert item["productId"] is not None
    assert queued == [] and shop.calls == []
    assert len(shop.products) == 1

    # Sent again by hand, the draft finds the store's product by its SKU.
    from app.integrations.woocommerce.publish import WooCommercePublishService

    set_tenant_id(tenant_of(owner))
    result = await WooCommercePublishService(db_session).publish(
        product_id=uuid.UUID(item["productId"]),
        store_id=uuid.UUID(store_id),
        expected_updated_at=None,
        as_draft=True,
    )
    assert len(shop.products) == 1 and result.external_id == str(next(iter(shop.products)))


async def test_a_store_that_refuses_the_product_leaves_a_draft_and_the_reason(
    client: AsyncClient,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    shop.reject_writes = "Invalid product."
    batch = await start(client, headers, store_id, ONE_VARIANT)

    await run(owner, batch["batchId"])

    item = (await progress(client, headers, batch["batchId"]))["items"][0]
    assert item["state"] == "needs_attention"
    assert item["errorCode"] == "woocommerce_rejected"
    assert item["productId"] is not None
    assert shop.products == {}


async def test_one_products_failure_does_not_stop_the_rest(
    client: AsyncClient,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, GONE, ONE_VARIANT)

    await run(owner, batch["batchId"])

    items = by_id(await progress(client, headers, batch["batchId"]))
    assert items[GONE]["state"] == "failed"
    assert items[ONE_VARIANT]["state"] == "uploaded"


async def test_a_product_refused_for_quota_waits_in_the_queue_and_is_uploaded_later(
    client: AsyncClient,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production, 2026-12-23: the refusal was recorded as a permanent
    failure of the product, and the task went on to the next one."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS)
    supplier.out_of_quota = True

    # What the worker does on any run that still has waits left. The raise is
    # what makes ``BaseTask`` reschedule the task.
    with pytest.raises(AliExpressRateLimitError) as refused:
        await tasks._process_batch(tenant_of(owner), uuid.UUID(batch["batchId"]), may_wait=True)
    set_tenant_id(tenant_of(owner))

    assert refused.value.retry_after_seconds, "a refusal with no wait is retried within seconds"
    waiting = await progress(client, headers, batch["batchId"])
    assert waiting["finished"] is False
    assert {item["state"] for item in waiting["items"]} == {"queued"}
    assert {item["errorCode"] for item in waiting["items"]} == {None}
    # The second product was not spent on a refusal that was already known.
    assert supplier.methods().count("aliexpress.ds.product.get") == 1
    assert shop.products == {}

    supplier.out_of_quota = False
    await run(owner, batch["batchId"])

    after = await progress(client, headers, batch["batchId"])
    assert after["finished"] is True
    assert {item["state"] for item in after["items"]} == {"uploaded"}, after["items"]


async def test_a_quota_that_never_reopens_ends_the_batch_with_the_reason(
    client: AsyncClient,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The task's last run, with no waits left: the rows are closed with a
    reason the merchant can read, not left ``queued`` for good."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS)
    supplier.out_of_quota = True

    await tasks._process_batch(tenant_of(owner), uuid.UUID(batch["batchId"]), may_wait=False)
    set_tenant_id(tenant_of(owner))

    after = await progress(client, headers, batch["batchId"])
    assert after["finished"] is True
    assert {item["state"] for item in after["items"]} == {"failed"}
    assert {item["errorCode"] for item in after["items"]} == {"aliexpress_rate_limited"}


class TestWithoutAFreightQuote:
    """The real mapper, unstubbed: what a batch does today."""

    async def test_a_single_variant_product_is_imported_but_not_uploaded(
        self,
        client: AsyncClient,
        supplier: Supplier,
        shop: UsdWoo,
        queued: list[tuple[str, str]],
        worker: None,
    ) -> None:
        """AliExpress's product answer carries no freight, the pricing rule
        refuses to price without it, and WooCommerce publishing needs a
        price. So the draft is created and the upload is held back."""
        owner, headers, store_id = await workspace(client)
        batch = await start(client, headers, store_id, ONE_VARIANT)

        await run(owner, batch["batchId"])

        item = (await progress(client, headers, batch["batchId"]))["items"][0]
        assert item["state"] == "needs_attention", item
        assert item["productId"] is not None
        assert item["errorMessage"]
        assert shop.products == {}

    async def test_a_rule_that_assumes_zero_shipping_gets_it_uploaded(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        supplier: Supplier,
        shop: UsdWoo,
        queued: list[tuple[str, str]],
        worker: None,
    ) -> None:
        """The whole path with nothing standing in for the pricing step:
        the rule prices the import from its item cost alone, stamps the
        selling currency, and WooCommerce accepts the price."""
        owner, headers, store_id = await workspace(client, assume_zero_shipping=True)
        batch = await start(client, headers, store_id, ONE_VARIANT)

        await run(owner, batch["batchId"])

        item = (await progress(client, headers, batch["batchId"]))["items"][0]
        assert item["state"] == "uploaded", item
        variant = (
            await db_session.execute(
                sa.select(ProductVariant).where(
                    ProductVariant.product_id == uuid.UUID(item["productId"])
                )
            )
        ).scalar_one()
        assert variant.cost_price is not None
        assert variant.sell_price == variant.cost_price * Decimal("1.5")
        assert variant.sell_price_currency == "USD"
        [listed] = shop.products.values()
        assert listed["regular_price"] == f"{variant.sell_price:.2f}"


# -- Batches a task left unfinished ---------------------------------------------


async def test_a_batch_that_was_never_picked_up_is_sent_to_the_queue_again(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker was down when the batch was started, or the task was
    killed before its first product."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS)
    await forget_the_first_queueing(db_session, queued)
    await quiet_for(db_session, batch["batchId"], minutes=31)

    assert await sweep(owner) == {"requeued": 1, "resumed": 0, "needs_attention": 0, "failed": 0}
    assert queued == [(str(tenant_of(owner)), batch["batchId"])]

    # Sent once per quiet period, not on every run while the message waits.
    assert (await sweep(owner))["requeued"] == 0
    assert len(queued) == 1

    await run(owner, batch["batchId"])
    after = await progress(client, headers, batch["batchId"])
    assert after["finished"] is True
    assert {item["state"] for item in after["items"]} == {"uploaded"}
    assert len(shop.products) == 2


async def test_a_product_interrupted_before_its_draft_was_saved_is_done_again(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No draft on the row means the import never committed, and the store
    is only contacted after it does. Doing the product again is safe."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT)
    await set_rows(db_session, ONE_VARIANT, state="processing")
    await forget_the_first_queueing(db_session, queued)
    await quiet_for(db_session, batch["batchId"], minutes=31)

    assert await sweep(owner) == {"requeued": 1, "resumed": 1, "needs_attention": 0, "failed": 0}

    await run(owner, batch["batchId"])
    item = (await progress(client, headers, batch["batchId"]))["items"][0]
    assert item["state"] == "uploaded" and len(shop.products) == 1


async def test_rows_stuck_for_days_are_closed_with_the_reason_not_resumed(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shape found in production: one row ``processing``, the rest
    ``queued``, for days."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS, GONE)
    await run(owner, batch["batchId"])
    drafted = by_id(await progress(client, headers, batch["batchId"]))[ONE_VARIANT]["productId"]
    await set_rows(db_session, ONE_VARIANT, state="processing", finished_at=None)
    await set_rows(db_session, MANY_VARIANTS, state="processing", product_id=None, finished_at=None)
    await set_rows(
        db_session, GONE, state="queued", error_code=None, error_message=None, finished_at=None
    )
    products_in_store = len(shop.products)
    shop.calls.clear()
    supplier.calls.clear()
    queued.clear()
    await quiet_for(db_session, batch["batchId"], minutes=60 * 24 * 3, created_hours_ago=72)

    assert await sweep(owner) == {"requeued": 0, "resumed": 0, "needs_attention": 1, "failed": 2}

    after = await progress(client, headers, batch["batchId"])
    assert after["finished"] is True
    items = by_id(after)
    assert items[ONE_VARIANT]["state"] == "needs_attention"
    assert items[ONE_VARIANT]["errorCode"] == "upload_interrupted"
    assert items[ONE_VARIANT]["productId"] == drafted
    for external_id in (MANY_VARIANTS, GONE):
        assert items[external_id]["state"] == "failed"
        assert items[external_id]["errorCode"] == "import_interrupted"
        assert "Start the import again" in items[external_id]["errorMessage"]
    # Nothing was sent anywhere, and nothing was queued.
    assert queued == [] and shop.calls == [] and supplier.calls == []
    assert len(shop.products) == products_in_store

    # A second run finds nothing left to do.
    assert await sweep(owner) == {"requeued": 0, "resumed": 0, "needs_attention": 0, "failed": 0}


async def test_a_batch_a_task_is_still_working_on_is_left_alone(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One row touched a minute ago is a task alive, however old the others."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS)
    await quiet_for(db_session, batch["batchId"], minutes=120)
    await set_rows(
        db_session,
        ONE_VARIANT,
        state="processing",
        updated_at=sa.func.now() - sa.func.make_interval(0, 0, 0, 0, 0, 1),
    )
    await forget_the_first_queueing(db_session, queued)

    assert await sweep(owner) == {"requeued": 0, "resumed": 0, "needs_attention": 0, "failed": 0}
    states = by_id(await progress(client, headers, batch["batchId"]))
    assert states[ONE_VARIANT]["state"] == "processing"
    assert states[MANY_VARIANTS]["state"] == "queued" and queued == []


async def test_the_sweep_of_one_workspace_does_not_touch_anothers_batch(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
) -> None:
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT)
    await quiet_for(db_session, batch["batchId"], minutes=600, created_hours_ago=72)
    stranger = await register(client)
    await forget_the_first_queueing(db_session, queued)

    totals = await tasks._sweep_tenant(tenant_of(stranger))
    set_tenant_id(tenant_of(owner))

    assert totals == {"requeued": 0, "resumed": 0, "needs_attention": 0, "failed": 0}
    assert (await progress(client, headers, batch["batchId"]))["items"][0]["state"] == "queued"
    assert queued == []


async def test_two_deliveries_of_one_batch_cannot_both_take_a_product(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
) -> None:
    from app.services.category_import import CategoryImportService

    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT)
    set_tenant_id(tenant_of(owner))
    service = CategoryImportService(db_session)
    (item_id,) = await service.queued_item_ids(uuid.UUID(batch["batchId"]))

    assert await service.begin_item(item_id) is not None
    assert await service.begin_item(item_id) is None
    assert await tasks._process_item(item_id) == "not_claimed"
    assert shop.products == {} and "aliexpress.ds.product.get" not in supplier.methods()


async def test_at_the_time_limit_the_product_in_hand_is_closed_and_the_rest_stay_queued(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS, GONE)
    await run(owner, batch["batchId"])
    # ONE_VARIANT was mid-upload (its draft exists), MANY_VARIANTS mid-import.
    await set_rows(db_session, ONE_VARIANT, state="processing", finished_at=None)
    await set_rows(db_session, MANY_VARIANTS, state="processing", product_id=None, finished_at=None)
    await set_rows(
        db_session, GONE, state="queued", error_code=None, error_message=None, finished_at=None
    )
    ids = {
        row.external_id: row.id
        for row in (await db_session.scalars(sa.select(CategoryImportItem))).all()
    }
    tenant, batch_id = tenant_of(owner), uuid.UUID(batch["batchId"])

    first = await tasks._stop_at_time_limit(tenant, batch_id, ids[ONE_VARIANT])
    second = await tasks._stop_at_time_limit(tenant, batch_id, ids[MANY_VARIANTS])
    # A product that was finished after all is not reopened.
    third = await tasks._stop_at_time_limit(tenant, batch_id, ids[MANY_VARIANTS])
    set_tenant_id(tenant)

    assert (first["interrupted"], first["remaining"]) == ("needs_attention", 1)
    assert (second["interrupted"], second["remaining"]) == ("failed", 1)
    assert third["interrupted"] is None
    items = by_id(await progress(client, headers, batch["batchId"]))
    assert items[ONE_VARIANT]["errorCode"] == "upload_interrupted"
    assert items[MANY_VARIANTS]["errorCode"] == "import_timed_out"
    assert items[GONE]["state"] == "queued"


async def test_a_product_waiting_for_quota_is_left_alone_by_the_sweep(
    client: AsyncClient,
    db_session: AsyncSession,
    supplier: Supplier,
    shop: UsdWoo,
    queued: list[tuple[str, str]],
    worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row waiting for the quota is ``queued`` and was changed moments ago,
    so the sweep neither fails it nor finds it stuck in ``processing``. Only
    when the rescheduled task is lost does the sweep act, and then it sends
    the batch again."""
    priced(monkeypatch)
    owner, headers, store_id = await workspace(client)
    batch = await start(client, headers, store_id, ONE_VARIANT, MANY_VARIANTS)
    await forget_the_first_queueing(db_session, queued)
    supplier.out_of_quota = True
    nothing = {"requeued": 0, "resumed": 0, "needs_attention": 0, "failed": 0}

    with pytest.raises(AliExpressRateLimitError):
        await tasks._process_batch(tenant_of(owner), uuid.UUID(batch["batchId"]), may_wait=True)
    set_tenant_id(tenant_of(owner))

    async def states() -> set[str]:
        return {i["state"] for i in (await progress(client, headers, batch["batchId"]))["items"]}

    assert await states() == {"queued"}
    assert await sweep(owner) == nothing
    # The longest single wait is 15 minutes; 20 is past it, short of the sweep's 30.
    await quiet_for(db_session, batch["batchId"], minutes=20)
    assert await sweep(owner) == nothing
    assert await states() == {"queued"} and queued == []
    # The rescheduled task was lost: the sweep sends the batch again, and fails nothing.
    await quiet_for(db_session, batch["batchId"], minutes=31)
    assert await sweep(owner) == {**nothing, "requeued": 1}
    assert await states() == {"queued"}
