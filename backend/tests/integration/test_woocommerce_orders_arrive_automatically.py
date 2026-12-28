"""WooCommerce orders arrive without anyone clicking "Import recent orders".

Two halves, both against real Postgres and the W4b fake store:

* stores connected before a public webhook address was configured get their
  webhooks registered later, once, however often that is run;
* an hourly import brings in whatever a webhook did not.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.context import set_tenant_id
from app.core.encryption import decrypt, encrypt
from app.integrations.woocommerce.connection import (
    WEBHOOK_IDS_SETTING,
    WooCommerceConnectionService,
    webhook_secret_for,
)
from app.models.order import Order, OrderSource
from app.models.store import Store
from app.tasks.integrations import woocommerce as woo_tasks
from tests.integration.test_ebay_c1_api import register
from tests.integration.test_woocommerce_orders import connect, woo_order
from tests.integration.test_woocommerce_webhooks import (
    BASE,
    HookingFakeWoo,
    hook_url,
    shop,  # noqa: F401 — the fixture
    signed,
)

pytestmark = pytest.mark.integration

LOCAL = "http://localhost:8000/api/v1/integrations/woocommerce/webhooks"


@pytest.fixture
def tasks_share_the_test_session(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession) -> None:
    """The task opens its own transactions; point them at the test session so
    it sees the uncommitted rows the test made."""

    @asynccontextmanager
    async def shared() -> AsyncIterator[AsyncSession]:
        yield db_session
        await db_session.flush()

    monkeypatch.setattr(woo_tasks, "transaction", shared)


async def load(db_session: AsyncSession, store_id: str) -> Store:
    store = await db_session.scalar(
        sa.select(Store)
        .where(Store.id == uuid.UUID(store_id))
        .execution_options(populate_existing=True)
    )
    assert store is not None
    return store


async def connected_without_webhooks(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    site: str = "https://shop.example.com",
) -> tuple[str, str]:
    """As the three production stores were: connected while the callback
    base was not https, then the base is configured."""
    monkeypatch.setattr(settings.woocommerce, "webhook_callback_base", LOCAL)
    owner = await register(client)
    store_id = await connect(client, owner, site)
    monkeypatch.setattr(settings.woocommerce, "webhook_callback_base", BASE)
    tenant_id = str(owner["identity"]["tenant"]["id"])
    set_tenant_id(uuid.UUID(tenant_id))
    return tenant_id, store_id


async def order_count(db_session: AsyncSession, store_id: str) -> int:
    """This store's orders. Never "every order in the database": other test
    files commit rows of their own, and CI runs them in the same database."""
    count = await db_session.scalar(
        sa.select(sa.func.count())
        .select_from(Order)
        .where(Order.source == OrderSource.WOOCOMMERCE, Order.store_id == uuid.UUID(store_id))
    )
    return int(count or 0)


async def orders_of(db_session: AsyncSession, tenant_id: str) -> list[str]:
    """External ids of every order one workspace has, from any channel."""
    rows = await db_session.scalars(
        sa.select(Order.external_id)
        .where(Order.tenant_id == uuid.UUID(tenant_id))
        .order_by(Order.external_id)
    )
    return list(rows.all())


async def orders_anywhere(db_session: AsyncSession) -> int:
    """Every order row there is, in every workspace. Only ever compared with
    itself before and after a run, so rows other tests left do not matter."""
    return int(await db_session.scalar(sa.select(sa.func.count()).select_from(Order)) or 0)


# --- registering webhooks on a store that is already connected ---------------


async def test_an_already_connected_store_gets_its_webhooks_without_reconnecting(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    tenant_id, store_id = await connected_without_webhooks(client, monkeypatch)
    assert shop.webhooks == {}

    outcome = await WooCommerceConnectionService(db_session).ensure_webhooks(
        await load(db_session, store_id)
    )

    assert outcome == "registered"
    store = await load(db_session, store_id)
    secret = webhook_secret_for(store)
    assert secret
    assert sorted(h["topic"] for h in shop.webhooks.values()) == ["order.created", "order.updated"]
    for hook in shop.webhooks.values():
        assert hook["delivery_url"] == f"{BASE}/{tenant_id}/{store_id}"
        assert hook["secret"] == secret and hook["status"] == "active"
    assert store.settings[WEBHOOK_IDS_SETTING] == sorted(shop.webhooks)
    # The keys the merchant gave are still there, beside the new secret.
    assert json.loads(decrypt(store.encrypted_credentials or ""))["consumer_key"].startswith("ck_")

    # And a delivery signed with that secret is accepted.
    shop.orders = [woo_order(7)]
    body = json.dumps({"id": 7}).encode()
    response = await client.post(
        hook_url(tenant_id, store_id), content=body, headers=signed(secret, body)
    )
    assert response.status_code == 200, response.text
    assert await order_count(db_session, store_id) == 1


async def test_registering_again_changes_nothing_on_the_store(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    _, store_id = await connected_without_webhooks(client, monkeypatch)
    service = WooCommerceConnectionService(db_session)
    await service.ensure_webhooks(await load(db_session, store_id))
    secret = webhook_secret_for(await load(db_session, store_id))

    for _ in range(3):
        assert await service.ensure_webhooks(await load(db_session, store_id)) == "unchanged"

    assert len(shop.created) == 2 and shop.updated == [] and shop.deleted == []
    assert webhook_secret_for(await load(db_session, store_id)) == secret


async def test_webhooks_the_store_has_but_we_never_recorded_are_adopted_not_doubled(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    """The registration reached the store and the transaction recording it
    was lost: the store has two webhooks, this side has no ids and no secret."""
    _, store_id = await connected_without_webhooks(client, monkeypatch)
    service = WooCommerceConnectionService(db_session)
    await service.ensure_webhooks(await load(db_session, store_id))
    store = await load(db_session, store_id)
    lost_secret = webhook_secret_for(store)
    credentials = json.loads(decrypt(store.encrypted_credentials or ""))
    credentials.pop("webhook_secret")
    store.encrypted_credentials = encrypt(json.dumps(credentials))
    store.settings = {}
    await db_session.flush()

    assert await service.ensure_webhooks(await load(db_session, store_id)) == "registered"

    assert len(shop.created) == 2 and len(shop.webhooks) == 2 and shop.deleted == []
    store = await load(db_session, store_id)
    secret = webhook_secret_for(store)
    assert secret and secret != lost_secret
    assert {hook["secret"] for hook in shop.webhooks.values()} == {secret}
    assert store.settings[WEBHOOK_IDS_SETTING] == sorted(shop.webhooks)


async def test_a_switched_off_webhook_a_duplicate_and_an_old_address_are_repaired(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    tenant_id, store_id = await connected_without_webhooks(client, monkeypatch)
    service = WooCommerceConnectionService(db_session)
    await service.ensure_webhooks(await load(db_session, store_id))
    created, updated = sorted(
        shop.webhooks, key=lambda hook_id: str(shop.webhooks[hook_id]["topic"])
    )
    # WooCommerce switches a webhook off after five failed deliveries.
    shop.webhooks[created]["status"] = "disabled"
    # A second order.updated at the same address, and one of ours left at an
    # address that is no longer configured.
    shop.webhooks[990] = {**shop.webhooks[updated], "id": 990}
    shop.webhooks[991] = {
        **shop.webhooks[updated],
        "id": 991,
        "delivery_url": f"https://old.example/hooks/{tenant_id}/{store_id}",
    }
    # Somebody else's webhook on the same store is not ours to touch.
    shop.webhooks[992] = {
        "id": 992,
        "topic": "order.created",
        "delivery_url": "https://other-app.example/hook",
        "status": "active",
    }

    assert await service.ensure_webhooks(await load(db_session, store_id)) == "registered"

    assert shop.webhooks[created]["status"] == "active"
    assert sorted(shop.deleted) == [990, 991]
    assert sorted(shop.webhooks) == sorted([created, updated, 992])
    assert len(shop.created) == 2
    assert await service.ensure_webhooks(await load(db_session, store_id)) == "unchanged"


async def test_a_store_that_refuses_is_reported_and_nothing_is_raised(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    _, store_id = await connected_without_webhooks(client, monkeypatch)
    service = WooCommerceConnectionService(db_session)
    shop.refuse_webhooks = True

    assert await service.ensure_webhooks(await load(db_session, store_id)) == "failed"
    store = await load(db_session, store_id)
    assert "Live order updates could not be set up" in (store.last_error or "")
    assert webhook_secret_for(store) is None and shop.webhooks == {}

    # Once the store allows it, the message goes away with the cause.
    shop.refuse_webhooks = False
    assert await service.ensure_webhooks(await load(db_session, store_id)) == "registered"
    assert (await load(db_session, store_id)).last_error is None


async def test_nothing_is_registered_without_a_public_https_address(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    _, store_id = await connected_without_webhooks(client, monkeypatch)
    monkeypatch.setattr(settings.woocommerce, "webhook_callback_base", LOCAL)

    outcome = await WooCommerceConnectionService(db_session).ensure_webhooks(
        await load(db_session, store_id)
    )

    assert outcome == "not_configured" and shop.webhooks == {}
    assert not [r for r in shop.requests if "/webhooks" in r.url.path]


# --- the hourly import ----------------------------------------------------------


@pytest.mark.usefixtures("tasks_share_the_test_session")
async def test_the_hourly_run_imports_orders_and_registers_missing_webhooks(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    _, store_id = await connected_without_webhooks(client, monkeypatch)
    shop.orders = [woo_order(1), woo_order(2, status="completed")]

    totals = await woo_tasks._import_for_tenant()

    assert totals == {"stores": 1, "failed": 0, "fetched": 2, "created": 2, "webhooks": 1}
    assert len(shop.webhooks) == 2
    assert await order_count(db_session, store_id) == 2
    assert await db_session.scalar(sa.select(Order).where(Order.external_id == f"{store_id}:1"))


@pytest.mark.usefixtures("tasks_share_the_test_session")
async def test_an_order_that_also_arrived_by_webhook_is_not_duplicated(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    tenant_id, store_id = await connected_without_webhooks(client, monkeypatch)
    await woo_tasks._import_for_tenant()  # registers the webhooks
    secret = webhook_secret_for(await load(db_session, store_id))
    assert secret
    shop.orders = [woo_order(7)]
    body = json.dumps({"id": 7}).encode()
    delivered = await client.post(
        hook_url(tenant_id, store_id), content=body, headers=signed(secret, body)
    )
    assert delivered.status_code == 200, delivered.text
    assert await order_count(db_session, store_id) == 1

    set_tenant_id(uuid.UUID(tenant_id))  # the receiver cleared it
    first = await woo_tasks._import_for_tenant()
    second = await woo_tasks._import_for_tenant()

    assert (first["fetched"], first["created"]) == (1, 0)
    assert (second["fetched"], second["created"]) == (1, 0)
    assert await order_count(db_session, store_id) == 1


@pytest.mark.usefixtures("tasks_share_the_test_session")
async def test_a_store_with_order_sync_switched_off_is_left_alone(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    _, store_id = await connected_without_webhooks(client, monkeypatch)
    store = await load(db_session, store_id)
    store.order_sync_enabled = False
    await db_session.flush()
    shop.orders = [woo_order(1)]

    totals = await woo_tasks._import_for_tenant()

    assert totals["stores"] == 0
    assert shop.order_queries == [] and shop.webhooks == {}
    assert await order_count(db_session, store_id) == 0


@pytest.mark.usefixtures("tasks_share_the_test_session")
async def test_the_run_touches_only_the_bound_workspaces_stores(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    """Tenant isolation: the stores are found through the scoped repository,
    so a run for one workspace never reads or calls another's store."""
    other_tenant, other_store = await connected_without_webhooks(
        client, monkeypatch, "https://other.example.com"
    )
    tenant_id, store_id = await connected_without_webhooks(client, monkeypatch)
    shop.orders = [woo_order(1)]
    shop.requests.clear()
    before = await orders_anywhere(db_session)

    totals = await woo_tasks._import_for_tenant()

    assert totals["stores"] == 1
    # The other workspace's store was not called...
    assert {request.headers["host"] for request in shop.requests} == {"shop.example.com"}
    # ...the bound workspace got its one order...
    assert await orders_of(db_session, tenant_id) == [f"{store_id}:1"]
    # ...the other workspace got none, and neither did anyone else: the run
    # added exactly one order row to the whole table.
    assert await orders_of(db_session, other_tenant) == []
    assert await order_count(db_session, other_store) == 0
    assert await orders_anywhere(db_session) == before + 1
    assert webhook_secret_for(await load(db_session, other_store)) is None


@pytest.mark.usefixtures("tasks_share_the_test_session")
async def test_one_unreachable_store_does_not_stop_the_others(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shop: HookingFakeWoo,  # noqa: F811
) -> None:
    monkeypatch.setattr(settings.woocommerce, "webhook_callback_base", LOCAL)
    owner = await register(client)
    good = await connect(client, owner, "https://shop.example.com")
    down = await connect(client, owner, "https://down.example.com")
    tenant_id = str(owner["identity"]["tenant"]["id"])
    set_tenant_id(uuid.UUID(tenant_id))
    shop.orders = [woo_order(1)]
    shop.down_hosts = {"down.example.com"}

    totals = await woo_tasks._import_for_tenant()

    assert (totals["stores"], totals["failed"], totals["created"]) == (2, 1, 1)
    assert await orders_of(db_session, tenant_id) == [f"{good}:1"]
    assert await order_count(db_session, down) == 0
