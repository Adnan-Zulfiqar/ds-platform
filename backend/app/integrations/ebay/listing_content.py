"""What a product becomes on eBay (EBAY-C3) — one place for readiness and publish.

Publish readiness and the publish itself must agree on what is sent, or a
product passes the check and fails at eBay. Both call ``offer_terms`` and
``listing_text`` here.

First cut (D-C3-5): one enabled variant (or none), condition NEW.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from app.domain.listing_title import TITLE_LIMITS, channel_title
from app.domain.money import normalise_currency
from app.models.product import Product, ProductVariant
from app.services.stock_settings import listed_quantity

#: eBay's title limit; ``channel_title`` fits titles to it.
EBAY_TITLE_MAX = TITLE_LIMITS["ebay"]
#: eBay accepts up to 24 pictures per listing.
EBAY_MAX_IMAGES = 24


@dataclass(frozen=True, slots=True)
class OfferTerms:
    price: Decimal | None
    currency: str | None
    quantity: int
    variant: ProductVariant | None
    #: More than one enabled variant: not supported in the first cut.
    multiple_variants: bool


def ebay_sku(product_id: uuid.UUID, country: str) -> str:
    """Deterministic, so a retried publish adopts the inventory item and offer
    it already created instead of making a second listing.

    **Per marketplace.** eBay keys an inventory item by SKU across the whole
    seller account; one SKU on two marketplaces would let publishing to the
    second rewrite the first live listing's text, item specifics and stock.
    ``dp-<country>-<product id>`` is 42 of eBay's 50 characters.
    """
    return f"dp-{country.lower()}-{product_id}"


def live_variants(product: Product) -> list[ProductVariant]:
    """The variants a channel may sell: enabled and not removed."""
    return [
        v
        for v in product.variants
        if getattr(v, "deleted_at", None) is None and getattr(v, "is_enabled", True)
    ]


def offer_terms(product: Product, *, publish_quantity: int | None = None) -> OfferTerms:
    """Price, currency and quantity eBay would be sent.

    ``publish_quantity`` is the workspace's listed-stock setting
    (``StockSettingsService.publish_quantity``); ``None`` lists the supplier's
    stock. Readiness passes nothing: it only asks whether the quantity is
    above zero, which the setting never changes.

    Only ``sell_price`` counts — the merchant's price from the Pricing tab —
    never the supplier ``list_price`` fallback Shopify publish tolerates:
    eBay must not receive a supplier's reference price as the listing price.
    """
    variants = live_variants(product)
    if len(variants) > 1:
        return OfferTerms(None, None, 0, None, multiple_variants=True)
    if variants:
        variant = variants[0]
        currency = variant.sell_price_currency
        return OfferTerms(
            price=variant.sell_price,
            currency=normalise_currency(currency) if currency else None,
            quantity=listed_quantity(variant.stock_quantity, publish_quantity),
            variant=variant,
            multiple_variants=False,
        )
    return OfferTerms(
        price=product.sell_price,
        currency=normalise_currency(product.currency) if product.currency else None,
        quantity=listed_quantity(product.stock_quantity, publish_quantity),
        variant=None,
        multiple_variants=False,
    )


def image_urls(product: Product) -> list[str]:
    """Live images in position order; eBay fetches them, so only https."""
    images = sorted(
        (
            image
            for image in product.images
            if image.url and getattr(image, "deleted_at", None) is None
        ),
        key=lambda image: image.position,
    )
    return [image.url for image in images if image.url.startswith("https://")][:EBAY_MAX_IMAGES]


def listing_text(product: Product, *, channel: str = "ebay") -> tuple[str, str]:
    """``(title, description)`` as ``channel`` receives them.

    The title is the draft's, fitted to the channel (``channel_title``); the
    description is the draft's own, or the title when it has none.
    """
    title = channel_title(product.title or "", channel)
    description = (product.description or "").strip() or title
    return title, description


__all__ = [
    "EBAY_MAX_IMAGES",
    "EBAY_TITLE_MAX",
    "OfferTerms",
    "ebay_sku",
    "image_urls",
    "listing_text",
    "offer_terms",
]
