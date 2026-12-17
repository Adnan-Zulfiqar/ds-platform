"""Keep a published WooCommerce product's price and stock current (Track E7, W3).

Mirrors EBAY-C4. One ``PUT /products/{id}`` per WooCommerce listing,
carrying **absolute** values (``regular_price``, ``stock_quantity``). A task
that runs twice (at-least-once delivery) sends the same numbers twice and
nothing drifts. Title, description and images change only through a publish.

**A variable product is updated variation by variation.** A listing whose
``external_variant_map`` is not empty was published as a variable product;
its price and stock live on the variations, so the push is one
``POST /products/{id}/variations/batch`` with an ``update`` per variation.
It only updates variations the last publish recorded:

* a variant enabled since then is not on the store yet and is left for the
  next publish, which is what creates variations;
* a variant disabled or removed since then gets stock 0 (when stock sync is
  on) so it stops selling at once; the next publish switches it off.

**The store's own sync switches decide what is sent.** ``pricing_sync_enabled``
off: no price. ``inventory_sync_enabled`` off: no stock. Both off: no request
at all, and the listing row is left exactly as it was (a skipped listing is
not a failed one). The switches gate these pushes only; a publish the merchant
asks for still sends price and stock.

What is recorded, and when:

* A local reason it cannot be sent (no price, wrong currency, a simple
  listing whose draft has since gained variants), or the store's own
  refusal, including of one variation → that listing is marked ERROR with
  the reason. The call returns normally so the record is committed.
* A store that is disconnected or was never verified → ERROR "reconnect".
* Store unreachable or 5xx → raised, so the Celery task retries with backoff
  and the listing is left as it was.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.logging import get_logger
from app.domain.money import normalise_currency
from app.integrations.ebay.listing_content import OfferTerms, live_variants, offer_terms
from app.integrations.ebay.price_quantity import PriceQuantityOutcome
from app.integrations.woocommerce.client import (
    WooCommerceAuthError,
    WooCommerceClient,
    WooCommerceRejectedError,
)
from app.integrations.woocommerce.connection import WooCommerceConnectionService, is_usable
from app.integrations.woocommerce.variations import (
    BATCH_LIMIT,
    VariableTerms,
    batch_errors,
    variable_terms,
)
from app.models.product import Product
from app.models.shopify import ListingSyncStatus, StoreListing
from app.models.store import Store, StorePlatform
from app.repositories.product import ProductRepository
from app.repositories.shopify import StoreListingRepository
from app.repositories.store import StoreRepository
from app.services.stock_settings import StockSettingsService

logger = get_logger(__name__)

RECONNECT_MESSAGE = (
    "This WooCommerce store needs to be reconnected before price and stock can be sent."
)


class WooCommercePriceQuantitySync:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.products = ProductRepository(session)
        self.listings = StoreListingRepository(session)
        self.stores = StoreRepository(session)
        self.connections = WooCommerceConnectionService(session)

    async def push(self, product_id: uuid.UUID) -> PriceQuantityOutcome:
        outcome = PriceQuantityOutcome()
        targets = await self._woocommerce_listings(product_id)
        if not targets:
            return outcome
        outcome.listings = len(targets)

        product = await self._load_product(product_id)
        if product is None:  # soft-deleted since the change was queued
            return outcome
        publish_quantity = await StockSettingsService(self.session).publish_quantity()
        terms = offer_terms(product, publish_quantity=publish_quantity)
        variable = variable_terms(live_variants(product), publish_quantity=publish_quantity)

        for listing, store in targets:
            if store.sync_paused_at is not None:  # an operator paused it (D-019)
                continue
            send_price = store.pricing_sync_enabled
            send_stock = store.inventory_sync_enabled
            if not send_price and not send_stock:  # the merchant switched both off
                continue
            variation_ids = {
                str(key): str(value) for key, value in (listing.external_variant_map or {}).items()
            }
            if variation_ids:
                reason = self._variable_reason(
                    terms=variable,
                    variation_ids=variation_ids,
                    store=store,
                    send_price=send_price,
                )
            else:
                reason = self._local_reason(terms=terms, store=store, send_price=send_price)
            if reason is not None:
                await self._fail(listing, reason, outcome)
                continue
            if not is_usable(store):
                await self._fail(listing, RECONNECT_MESSAGE, outcome)
                continue
            client = self.connections.client_for(store)
            try:
                if variation_ids:
                    await self._push_variations(
                        client,
                        parent_id=listing.external_product_id,
                        terms=variable,
                        variation_ids=variation_ids,
                        send_price=send_price,
                        send_stock=send_stock,
                    )
                else:
                    body: dict[str, object] = {}
                    if send_price:
                        body["regular_price"] = f"{terms.price:.2f}"
                    if send_stock:
                        body["manage_stock"] = True
                        body["stock_quantity"] = terms.quantity
                    await client.put(f"/products/{listing.external_product_id}", body)
            except WooCommerceAuthError:
                await self._fail(listing, RECONNECT_MESSAGE, outcome)
                continue
            except WooCommerceRejectedError as exc:
                await self._fail(listing, exc.message, outcome)
                continue
            await self.listings.update(
                listing,
                status=ListingSyncStatus.SYNCED,
                last_synced_at=datetime.now(UTC),
                last_error=None,
            )
            outcome.synced += 1
        logger.info(
            "woocommerce_price_quantity_pushed",
            product_id=str(product_id),
            synced=outcome.synced,
            failed=outcome.failed,
        )
        return outcome

    @staticmethod
    async def _push_variations(
        client: WooCommerceClient,
        *,
        parent_id: str,
        terms: VariableTerms,
        variation_ids: dict[str, str],
        send_price: bool,
        send_stock: bool,
    ) -> None:
        updates: list[dict[str, object]] = []
        on_sale: set[str] = set()
        for variation in terms.variations:
            remote_id = variation_ids.get(str(variation.variant.id))
            if remote_id is None:
                continue  # not on the store yet; a publish creates it
            on_sale.add(remote_id)
            item: dict[str, object] = {"id": int(remote_id)}
            if send_price:
                item["regular_price"] = f"{variation.price:.2f}"
            if send_stock:
                item["manage_stock"] = True
                item["stock_quantity"] = variation.quantity
            updates.append(item)
        if send_stock:
            # Disabled or removed since the last publish: stop it selling.
            updates.extend(
                {"id": int(remote_id), "manage_stock": True, "stock_quantity": 0}
                for remote_id in variation_ids.values()
                if remote_id not in on_sale
            )
        for start in range(0, len(updates), BATCH_LIMIT):
            answer = await client.post(
                f"/products/{parent_id}/variations/batch",
                {"update": updates[start : start + BATCH_LIMIT]},
            )
            errors = batch_errors(answer)
            if errors:
                raise WooCommerceRejectedError(f"WooCommerce: {errors[0][:300]}")

    @staticmethod
    def _variable_reason(
        *,
        terms: VariableTerms,
        variation_ids: dict[str, str],
        store: Store,
        send_price: bool,
    ) -> str | None:
        """Why a variable listing cannot be pushed, judged only on the
        variations the store has (the ones the push would write)."""
        if not send_price:
            return None
        listed = [v for v in terms.variations if str(v.variant.id) in variation_ids]
        if any(v.price is None or v.price <= 0 for v in listed):
            return "A variant of this product has no selling price for this store."
        store_currency = normalise_currency(store.currency)
        for variation in listed:
            if variation.currency != store_currency:
                return (
                    f"A variant's price is in {variation.currency or 'an unrecorded currency'}, "
                    f"but this WooCommerce store sells in {store.currency}."
                )
        return None

    @staticmethod
    def _local_reason(*, terms: OfferTerms, store: Store, send_price: bool) -> str | None:
        if terms.multiple_variants:
            return (
                "This product now has several variants. Publish it to WooCommerce "
                "again to list them."
            )
        if not send_price:
            # Price sync is off for this store: a missing or foreign-currency
            # price is not this push's business, and must not fail the stock.
            return None
        if terms.price is None or terms.price <= 0:
            return "This product has no selling price for this store."
        if terms.currency != normalise_currency(store.currency):
            return (
                f"The price is in {terms.currency or 'an unrecorded currency'}, "
                f"but this WooCommerce store sells in {store.currency}."
            )
        return None

    async def _fail(
        self, listing: StoreListing, reason: str, outcome: PriceQuantityOutcome
    ) -> None:
        await self.listings.update(
            listing,
            status=ListingSyncStatus.ERROR,
            last_error=reason[:2000],
            last_failed_sync_at=datetime.now(UTC),
        )
        outcome.failed += 1
        outcome.reasons[str(listing.id)] = reason

    async def _woocommerce_listings(
        self, product_id: uuid.UUID
    ) -> list[tuple[StoreListing, Store]]:
        rows = await self.listings.list_for_product(product_id)
        out: list[tuple[StoreListing, Store]] = []
        for listing in rows:
            if not listing.external_product_id:
                continue
            store = await self.stores.get_by_id(listing.store_id)
            if store is not None and store.platform is StorePlatform.WOOCOMMERCE:
                out.append((listing, store))
        return out

    async def _load_product(self, product_id: uuid.UUID) -> Product | None:
        result = await self.session.execute(
            self.products._base_query()
            .where(Product.id == product_id)
            .options(selectinload(Product.variants))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()


__all__ = ["RECONNECT_MESSAGE", "WooCommercePriceQuantitySync"]
