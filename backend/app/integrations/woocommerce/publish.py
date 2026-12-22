"""Publish one draft to WooCommerce, as a simple or a variable product.

Same shape as eBay C3: readiness first (channel ``woocommerce``) under the
product row lock, then create-or-update on the store, then record the
listing.

**Never two products for one draft.** The SKU is derived from the product
id. Before creating, the listing row's product id is tried, then the store
is searched by SKU. A retried publish — after a timeout that hid a success,
say — therefore adopts the product the first attempt made.

**Images are sent on create only.** WooCommerce downloads every image URL
it is given into the site's media library on each save. Re-sending them on
every update would fill the merchant's library with copies. Changing images
after the first publish is therefore done in WordPress for now; the
limitation is recorded in the W2 doc.

**Live or as a WooCommerce draft.** ``as_draft=False`` (the default, and what
every caller before the category batch passed) sends ``status: publish`` on
both create and update. ``as_draft=True`` creates the product with
WooCommerce's own ``draft`` status, so it sits in WordPress for the merchant
to review and is not on the storefront. On an *update* in draft mode the
status is not sent at all: a rerun must not pull back a product the merchant
has since published in WordPress.

The listing row records what WooCommerce answered, not what was asked:
``online_store_published`` is true only when the store reports ``publish``,
and a draft gets no storefront link and no ``published_at``.

**Several variants: a variable product (owner decision 2026-12-17).** A
draft with one enabled variant is a ``simple`` product, exactly as before.
With more than one it is a ``variable`` product: the parent carries the
attributes, and each enabled variant is a variation with its own price,
stock, SKU and (on create) image, written through
``/products/{id}/variations/batch``.

* **Never two variations for one variant.** The variation SKU is derived
  from the variant id; before writing, the store's variations are listed
  and matched by SKU, so a retry updates what the first attempt made.
* **A variant that was disabled or removed is switched off, not deleted.**
  Its variation is set to WooCommerce's ``private`` status (the "Enabled"
  box in WordPress, unticked): it cannot be bought, its order history
  stays, and enabling the variant again brings it back. Variations the
  merchant added in WordPress are not ours and are left alone.
* **Variable stays variable.** A product already variable on the store is
  not turned back into a simple one when the draft drops to one variant:
  that would strand its variations. A simple product does become variable
  when its draft gains variants.
* **A new live product is created as a draft first.** A variable product
  with no variations shows as unavailable, so the parent goes live only
  after its variations are written. If they fail, a draft is left behind
  and the next publish adopts it.
* ``external_variant_map`` on the listing holds variant id -> variation id.
  A non-empty map is how the price/stock push knows the listing is a
  variable product.
"""

from __future__ import annotations

import re
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.integrations.ebay.listing_content import (
    image_urls,
    listing_text,
    live_variants,
    offer_terms,
)
from app.integrations.woocommerce.client import WooCommerceClient, WooCommerceRejectedError
from app.integrations.woocommerce.connection import WooCommerceConnectionService
from app.integrations.woocommerce.variations import (
    BATCH_LIMIT,
    VARIATION_SKU_PREFIX,
    VariableTerms,
    batch_errors,
    variable_terms,
)
from app.models.product import Product
from app.models.shopify import ListingContentSource, ListingSyncStatus, StoreListing
from app.repositories.product import ProductRepository
from app.repositories.shopify import StoreListingRepository
from app.repositories.store import StoreRepository
from app.services.publish_readiness import CHANNEL_WOOCOMMERCE, PublishReadinessService
from app.services.stock_settings import StockSettingsService

logger = get_logger(__name__)

PUBLISH_LOCK_TIMEOUT_MS = 30_000
#: WooCommerce accepts at most this many gallery images per product in one
#: request without timing out on shared hosting.
MAX_IMAGES = 10


#: WooCommerce's product statuses that a shopper can see.
_LIVE_STATUS = "publish"
#: A variation that exists but cannot be bought: "Enabled" unticked.
_VARIATION_OFF = "private"
_VARIABLE = "variable"


def _admin_edit_url(store_url: str | None, external_id: str) -> str | None:
    """The product's edit screen in WordPress, where a draft is reviewed.

    Built only from the store address the merchant connected, and only when
    that is https; a site in a sub-folder keeps its path.
    """
    parts = urlsplit(store_url or "")
    if parts.scheme != "https" or not parts.netloc:
        return None
    base = f"https://{parts.netloc}{parts.path.rstrip('/')}"
    return f"{base}/wp-admin/post.php?post={external_id}&action=edit"


def _type_of(remote: dict[str, Any]) -> str | None:
    kind = remote.get("type")
    return kind if isinstance(kind, str) else None


def woocommerce_sku(product_id: uuid.UUID) -> str:
    """One SKU per draft. A WooCommerce site is one catalogue, so unlike eBay
    there is no marketplace dimension to keep apart."""
    return f"dp-{product_id}"


#: AliExpress serves the same ``/kf/`` image from several hosts. WordPress
#: downloads every image itself and fails the whole product on one refused
#: download. Measured from the production server on 2026-12-18: ``ae01.alicdn.com``
#: answered 5 of 10 requests (TLS reset), ``ae-pic-a1.aliexpress-media.com``
#: 10 of 10, for the same file. So images bound for WooCommerce are sent from
#: the reliable host. Only ``aeNN.alicdn.com/kf/`` is rewritten; anything else
#: is sent as it is.
_ALICDN_HOST = re.compile(r"^ae\d+\.alicdn\.com$")
_RELIABLE_IMAGE_HOST = "ae-pic-a1.aliexpress-media.com"


def fetchable_image_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme == "https"
        and _ALICDN_HOST.match(parts.hostname or "")
        and parts.path.startswith("/kf/")
    ):
        return parts._replace(netloc=_RELIABLE_IMAGE_HOST).geturl()
    return url


#: Variations written per batch request. WooCommerce accepts 100, but each
#: new image in the request is downloaded by WordPress before it answers;
#: see ``_write_variations``.
_WRITE_CHUNK = 20

_Operation = tuple[str, dict[str, Any]]


def _media_id(image: object) -> int | None:
    if isinstance(image, dict):
        media_id = image.get("id")
        if isinstance(media_id, int) and media_id > 0:
            return media_id
    return None


def _uploaded_images(sent: list[str], remote: object) -> dict[str, int]:
    """Image address -> media id for the images a new product was created
    with. WooCommerce answers ``images`` in the order sent, under its own
    addresses, so the match is by position, and only when the counts agree."""
    images = remote.get("images") if isinstance(remote, dict) else None
    if not isinstance(images, list) or len(images) != len(sent):
        return {}
    found: dict[str, int] = {}
    for src, image in zip(sent, images, strict=True):
        media_id = _media_id(image)
        if media_id is not None:
            found.setdefault(src, media_id)
    return found


def _next_chunk(
    pending: list[_Operation], known: dict[str, int]
) -> tuple[list[_Operation], list[_Operation]]:
    """The next batch request, and what is left for later ones.

    An image already in the store is sent by media id, so WordPress does not
    download it again. An image not yet in the store is sent once per
    request; a second variation with it waits for a later request, by which
    time the first has given it a media id. The first operation always fits,
    so every call makes progress.
    """
    chunk: list[_Operation] = []
    later: list[_Operation] = []
    fetching: set[str] = set()
    for kind, item in pending:
        if len(chunk) >= _WRITE_CHUNK:
            later.append((kind, item))
            continue
        src = item.get("image", {}).get("src") if kind == "create" else None
        if isinstance(src, str):
            if src in known:
                item = {**item, "image": {"id": known[src]}}
            elif src in fetching:
                later.append((kind, item))
                continue
            else:
                fetching.add(src)
        chunk.append((kind, item))
    return chunk, later


@dataclass(frozen=True, slots=True)
class WooCommercePublishResult:
    listing: StoreListing
    external_id: str
    storefront_url: str
    created: bool
    #: What WooCommerce says the product's status is now (``publish``,
    #: ``draft``, ``pending``, ...). ``None`` when the store did not say.
    remote_status: str | None = None
    admin_url: str | None = None

    @property
    def is_live(self) -> bool:
        return self.remote_status == _LIVE_STATUS


class WooCommercePublishService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.products = ProductRepository(session)
        self.stores = StoreRepository(session)
        self.listings = StoreListingRepository(session)
        self.connections = WooCommerceConnectionService(session)

    async def publish(
        self,
        *,
        product_id: uuid.UUID,
        store_id: uuid.UUID,
        expected_updated_at: datetime | None,
        as_draft: bool = False,
    ) -> WooCommercePublishResult:
        # The store calls of one publish share a connection; it is opened by
        # ``_publish`` once the store is known and closed here on every exit.
        async with AsyncExitStack() as connection:
            return await self._publish(
                connection,
                product_id=product_id,
                store_id=store_id,
                expected_updated_at=expected_updated_at,
                as_draft=as_draft,
            )

    async def _publish(
        self,
        connection: AsyncExitStack,
        *,
        product_id: uuid.UUID,
        store_id: uuid.UUID,
        expected_updated_at: datetime | None,
        as_draft: bool,
    ) -> WooCommercePublishResult:
        # Track E6b: a new listing must fit the plan (republishing is free).
        from app.services.entitlements import BillingGate

        await BillingGate(self.session).require_room_for(product_id=product_id, store_id=store_id)
        locked = await self.products.lock_for_update(product_id, timeout_ms=PUBLISH_LOCK_TIMEOUT_MS)
        if locked is None:
            raise NotFoundError("Product not found.")
        await PublishReadinessService(self.session).require_publishable(
            channel=CHANNEL_WOOCOMMERCE,
            product_id=product_id,
            store_id=store_id,
            expected_updated_at=expected_updated_at,
        )
        store = await self.stores.get_by_id_or_raise(store_id)
        product = await self._load_product(product_id)
        client = self.connections.client_for(store)
        await connection.enter_async_context(client.keep_alive())

        publish_quantity = await StockSettingsService(self.session).publish_quantity()
        title, description = listing_text(product, channel="woocommerce")
        sku = woocommerce_sku(product.id)
        body: dict[str, Any] = {"name": title, "description": description, "sku": sku}

        existing = await self.listings.get_for_product(store_id=store.id, product_id=product.id)
        remote_id, remote_type = await self._find_remote(client, existing, sku)
        variants = live_variants(product)
        variable: VariableTerms | None = None
        if len(variants) > 1 or (variants and remote_type == _VARIABLE):
            variable = variable_terms(variants, publish_quantity=publish_quantity)
            body["type"] = _VARIABLE
            # Stock is kept per variation; a parent-level figure would
            # override them all.
            body["manage_stock"] = False
            body["attributes"] = [
                {
                    "name": name,
                    "position": position,
                    "visible": True,
                    "variation": True,
                    "options": list(options),
                }
                for position, (name, options) in enumerate(variable.attributes)
            ]
        else:
            terms = offer_terms(product, publish_quantity=publish_quantity)
            body["type"] = "simple"
            body["regular_price"] = f"{terms.price:.2f}"
            body["manage_stock"] = True
            body["stock_quantity"] = terms.quantity

        sent_status: str | None = "draft" if as_draft else _LIVE_STATUS
        known_images: dict[str, int] = {}
        if remote_id is None:
            # A variable product is not shown until it has variations.
            body["status"] = "draft" if variable is not None else sent_status
            sent_images = [fetchable_image_url(url) for url in image_urls(product)[:MAX_IMAGES]]
            body["images"] = [{"src": src} for src in sent_images]
            remote = await client.post("/products", body)
            known_images = _uploaded_images(sent_images, remote)
        else:
            if as_draft:
                sent_status = None  # leave the status the merchant set in WordPress
            else:
                body["status"] = sent_status
            remote = await client.put(f"/products/{remote_id}", body)
        if not isinstance(remote, dict) or "id" not in remote:
            raise WooCommerceRejectedError("WooCommerce did not return the product.")
        external_id = str(remote["id"])

        variant_map: dict[str, str] = {}
        if variable is not None:
            variant_map = await self._write_variations(
                client,
                external_id,
                variable,
                known_images=known_images,
                parent_is_new=remote_id is None,
            )
            if remote_id is None and not as_draft:
                remote = await client.put(f"/products/{external_id}", {"status": _LIVE_STATUS})
                if not isinstance(remote, dict):
                    raise WooCommerceRejectedError("WooCommerce did not return the product.")
        # The store's answer is the record. It can differ from the request: a
        # key whose WordPress user may not publish gets ``pending``, and a
        # draft-mode update keeps whatever status the product has there.
        answered = remote.get("status")
        remote_status = answered if isinstance(answered, str) and answered else sent_status
        live = remote_status == _LIVE_STATUS
        admin_url = _admin_edit_url(store.storefront_url, external_id)
        if live:
            url = str(remote.get("permalink") or store.storefront_url or "")
        elif remote_status is None and existing is not None:
            url = existing.storefront_url or ""  # status unknown: change nothing
        else:
            # Not live: the permalink is a preview address that only works for
            # a signed-in WordPress user, so it is not kept as a shop link.
            url = ""

        now = datetime.now(UTC)
        values: dict[str, Any] = {
            "external_product_id": external_id,
            "external_sku": sku,
            "external_variant_map": variant_map,
            "storefront_url": url or None,
            "admin_url": admin_url,
            "online_store_published": live if remote_status is not None else None,
            "status": ListingSyncStatus.SYNCED,
            "last_synced_at": now,
            "last_error": None,
            "content_source": ListingContentSource.PRODUCT,
            "content_version_id": None,
        }
        # ``published_at`` means "went live", so a draft does not get one.
        went_live = live
        if existing is None:
            listing = await self.listings.create(
                store_id=store.id,
                product_id=product.id,
                published_at=now if went_live else None,
                **values,
            )
        else:
            if existing.published_at is None and went_live:
                values["published_at"] = now
            listing = await self.listings.update(existing, **values)
        logger.info(
            "woocommerce_published",
            product_id=str(product.id),
            store_id=str(store.id),
            created=remote_id is None,
            remote_status=remote_status,
            variations=len(variant_map),
        )
        return WooCommercePublishResult(
            listing=listing,
            external_id=external_id,
            storefront_url=url,
            created=remote_id is None,
            remote_status=remote_status,
            admin_url=admin_url,
        )

    async def _write_variations(
        self,
        client: WooCommerceClient,
        parent_id: str,
        terms: VariableTerms,
        *,
        known_images: dict[str, int],
        parent_is_new: bool = False,
    ) -> dict[str, str]:
        """Bring the store's variations in line with the draft's variants.

        Returns variant id -> variation id for the variants now on sale.
        Raises when the store refuses any one of them: a listing must not
        be recorded as published with a variation missing.

        WordPress downloads every image ``src`` it is sent, inside the
        request, and AliExpress variants share a handful of images (one per
        colour). Production, 2026-12-18: 60 variations sent in one batch
        took minutes, the request timed out while WordPress carried on, and
        the retry created 7 variations twice. So each image is downloaded
        once (``known_images`` maps an image address to the media id it
        already has, from the parent or an earlier chunk), and variations
        go in chunks of ``_WRITE_CHUNK``.

        ``parent_is_new``: the parent was created by this very publish, so
        the store has no variations to match and the listing request is
        skipped. A retry never takes this path: it finds the parent by its
        listing or its SKU, so it is not new, and the variations the first
        attempt made are listed and matched as before.
        """
        remote_by_sku: dict[str, dict[str, Any]] = {}
        page = 1
        while not parent_is_new:
            rows = await client.get(
                f"/products/{parent_id}/variations",
                {"per_page": str(BATCH_LIMIT), "page": str(page)},
            )
            if not isinstance(rows, list):
                raise WooCommerceRejectedError("WooCommerce did not return the variations.")
            for row in rows:
                if isinstance(row, dict) and row.get("sku") and "id" in row:
                    remote_by_sku[str(row["sku"])] = row
            if len(rows) < BATCH_LIMIT:
                break
            page += 1

        create: list[dict[str, Any]] = []
        update: list[dict[str, Any]] = []
        variant_map: dict[str, str] = {}
        for variation in terms.variations:
            item: dict[str, Any] = {
                "sku": variation.sku,
                "regular_price": f"{variation.price:.2f}",
                "manage_stock": True,
                "stock_quantity": variation.quantity,
                "status": _LIVE_STATUS,
                "attributes": [
                    {"name": name, "option": option} for name, option in variation.options
                ],
            }
            found = remote_by_sku.get(variation.sku)
            if found is None:
                # On create only, for the reason the parent's images are.
                image = variation.variant.image_url or ""
                if image.startswith("https://"):
                    item["image"] = {"src": fetchable_image_url(image)}
                create.append(item)
            else:
                variant_map[str(variation.variant.id)] = str(found["id"])
                update.append({"id": found["id"], **item})

        on_sale = {variation.sku for variation in terms.variations}
        for remote_sku, row in remote_by_sku.items():
            ours = remote_sku.startswith(VARIATION_SKU_PREFIX)
            if ours and remote_sku not in on_sale and row.get("status") != _VARIATION_OFF:
                update.append({"id": row["id"], "status": _VARIATION_OFF})

        sku_to_variant = {v.sku: str(v.variant.id) for v in terms.variations}
        known = dict(known_images)
        pending = [("create", item) for item in create] + [("update", item) for item in update]
        while pending:
            chunk, pending = _next_chunk(pending, known)
            payload: dict[str, Any] = {}
            for kind, item in chunk:
                payload.setdefault(kind, []).append(item)
            answer = await client.post(f"/products/{parent_id}/variations/batch", payload)
            errors = batch_errors(answer)
            if errors:
                raise WooCommerceRejectedError(f"WooCommerce: {errors[0][:300]}")
            sent = [item["sku"] for kind, item in chunk if kind == "create"]
            made = answer.get("create") or []
            if len(made) != len(sent):
                raise WooCommerceRejectedError(
                    "WooCommerce did not confirm every variation it was sent."
                )
            # Answers come back in the order sent; the SKU is checked when
            # the store echoes it, and a mismatch is refused, not guessed.
            sent_items = [item for kind, item in chunk if kind == "create"]
            for sent_item, row in zip(sent_items, made, strict=True):
                sent_sku = sent_item["sku"]
                if not isinstance(row, dict) or not row.get("id"):
                    raise WooCommerceRejectedError(
                        "WooCommerce did not confirm every variation it was sent."
                    )
                if row.get("sku") not in (None, "", sent_sku):
                    raise WooCommerceRejectedError(
                        "WooCommerce answered with a different variation than was sent."
                    )
                variant_map[sku_to_variant[sent_sku]] = str(row["id"])
                src = sent_item.get("image", {}).get("src")
                media_id = _media_id(row.get("image"))
                if src and media_id is not None:
                    known[src] = media_id
        return variant_map

    async def _find_remote(
        self, client: WooCommerceClient, existing: StoreListing | None, sku: str
    ) -> tuple[str | None, str | None]:
        """The store's product for this draft, if one exists already, and
        the product type the store has it as."""
        if existing is not None and existing.external_product_id:
            try:
                found = await client.get(f"/products/{existing.external_product_id}")
            except WooCommerceRejectedError:
                found = None  # deleted in WordPress; fall through to the SKU search
            if isinstance(found, dict) and found.get("status") != "trash":
                return str(existing.external_product_id), _type_of(found)
        matches = await client.get("/products", {"sku": sku})
        if isinstance(matches, list):
            for match in matches:
                if isinstance(match, dict) and match.get("sku") == sku and "id" in match:
                    return str(match["id"]), _type_of(match)
        return None, None

    async def _load_product(self, product_id: uuid.UUID) -> Product:
        result = await self.session.execute(
            self.products._base_query()
            .where(Product.id == product_id)
            .options(selectinload(Product.variants), selectinload(Product.images))
            .execution_options(populate_existing=True)
        )
        product = result.scalar_one_or_none()
        if product is None:
            raise NotFoundError("Product not found.")
        return product


__all__ = ["WooCommercePublishResult", "WooCommercePublishService", "woocommerce_sku"]
