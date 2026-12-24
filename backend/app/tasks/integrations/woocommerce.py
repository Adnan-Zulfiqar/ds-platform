"""WooCommerce background tasks (Track E7, W3 and the hourly order import)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable
from typing import Any

from app.core.context import clear_context, set_tenant_id
from app.core.logging import get_logger
from app.database.session import transaction
from app.integrations.woocommerce.client import WooCommerceError
from app.integrations.woocommerce.connection import WooCommerceConnectionService, is_usable
from app.integrations.woocommerce.orders import WooCommerceOrderService
from app.integrations.woocommerce.price_quantity import WooCommercePriceQuantitySync
from app.models.store import StorePlatform
from app.repositories.store import StoreRepository
from app.repositories.tenant import TenantRepository
from app.workers.base import BaseTask
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

#: Window the hourly import asks each store for. Wider than the schedule so
#: a missed run leaves overlap, never a gap; overlap is free because the
#: import upserts.
_SCHEDULED_WINDOW_DAYS = 2


@celery_app.task(base=BaseTask, bind=True, name="woocommerce.push_price_quantity")
def push_price_quantity(self: Any, tenant_id: str, product_id: str, **_: Any) -> dict[str, Any]:
    """Send one product's current price and stock to its WooCommerce products.

    Idempotent: the store receives absolute values. A store that is
    unreachable raises, so ``BaseTask`` retries with backoff. Refusals are
    recorded on the listing and the task completes.
    """
    set_tenant_id(uuid.UUID(tenant_id))
    try:

        async def _run() -> dict[str, Any]:
            async with transaction() as session:
                outcome = await WooCommercePriceQuantitySync(session).push(uuid.UUID(product_id))
                return {
                    "listings": outcome.listings,
                    "synced": outcome.synced,
                    "failed": outcome.failed,
                }

        return asyncio.run(_run())
    finally:
        clear_context()


async def _active_tenants() -> list[uuid.UUID]:
    """Every workspace that could have a WooCommerce store.

    The tenants table, not the stores table: finding "workspaces with a
    WooCommerce store" directly would be a cross-tenant read of tenant-owned
    rows, which needs a class on the closed list in CLAUDE.md §4 and none
    there fits. The price is one small task per workspace per hour; a
    workspace without a WooCommerce store costs one indexed query.
    """
    async with transaction() as session:
        return await TenantRepository(session).active_ids()


async def _import_for_tenant() -> dict[str, int]:
    """One workspace's WooCommerce stores, inside its already bound context.

    Each store gets its own transactions, so one store that is down or has
    revoked its key does not undo another store's orders. Such a store is
    logged and left for the next hour rather than retried now: the retry
    would also repeat every healthy store's import.
    """
    async with transaction() as session:
        store_ids = [
            store.id
            for store in await StoreRepository(session).list_by_platform(StorePlatform.WOOCOMMERCE)
            # The merchant's own switch. An operator's pause (sync_paused_at)
            # is about price and stock; orders keep coming in under it.
            if is_usable(store) and store.order_sync_enabled
        ]
    totals = {"stores": len(store_ids), "failed": 0, "fetched": 0, "created": 0, "webhooks": 0}
    for store_id in store_ids:
        try:
            # Its own transaction: what it saves (the signing secret, the
            # webhook ids) must survive an import that fails afterwards.
            async with transaction() as session:
                store = await StoreRepository(session).get_by_id(store_id)
                if store is not None:
                    outcome = await WooCommerceConnectionService(session).ensure_webhooks(store)
                    totals["webhooks"] += outcome == "registered"
            async with transaction() as session:
                imported = await WooCommerceOrderService(session).import_recent(
                    store_id, days=_SCHEDULED_WINDOW_DAYS
                )
            totals["fetched"] += imported.fetched
            totals["created"] += imported.created
        except WooCommerceError as exc:
            totals["failed"] += 1
            logger.warning(
                "woocommerce_scheduled_import_failed", store_id=str(store_id), code=exc.code
            )
    return totals


@celery_app.task(base=BaseTask, bind=True, name="woocommerce.import_orders_all")
def import_orders_all(self: Any, **_: Any) -> dict[str, Any]:
    """Hourly: queue an order import per workspace."""
    tenants = asyncio.run(_active_tenants())
    for tenant_id in tenants:
        import_orders_one.delay(str(tenant_id))
    return {"queued": len(tenants)}


@celery_app.task(base=BaseTask, bind=True, name="woocommerce.import_orders_one")
def import_orders_one(self: Any, tenant_id: str, **_: Any) -> dict[str, Any]:
    """One workspace: register any missing order webhooks, then import the
    orders its WooCommerce stores changed in the last two days.

    Idempotent. An order is one row per ``(tenant, source, external id)``,
    so an order that also arrived by webhook is updated, not added. If the
    webhook and this import insert the same new order at the same moment,
    the unique constraint refuses the second insert, this task fails, and
    its retry finds the row and updates it.
    """
    set_tenant_id(uuid.UUID(tenant_id))
    try:
        return dict(asyncio.run(_import_for_tenant()))
    finally:
        clear_context()


def enqueue_price_quantity(tenant_id: uuid.UUID, product_ids: Iterable[uuid.UUID]) -> int:
    """Queue a push per product, after the change has committed. A broker
    outage is logged and swallowed, as for eBay: the edit itself is saved."""
    queued = 0
    for product_id in dict.fromkeys(product_ids):
        try:
            push_price_quantity.delay(str(tenant_id), str(product_id))
            queued += 1
        except Exception as exc:  # broker down: the edit is saved; see docstring
            logger.warning(
                "woocommerce_price_quantity_enqueue_failed",
                product_id=str(product_id),
                error=type(exc).__name__,
            )
    return queued


__all__ = [
    "enqueue_price_quantity",
    "import_orders_all",
    "import_orders_one",
    "push_price_quantity",
]
