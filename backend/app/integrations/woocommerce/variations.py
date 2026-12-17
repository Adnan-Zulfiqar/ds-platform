"""A draft's variants as WooCommerce variations (owner decision 2026-12-17).

Pure functions: what the store is told about each variant, with no I/O. The
publisher and the price/stock push both build their requests from here, so
the two cannot disagree about a variation's SKU or price.

**Attributes come from the variant's label.** The import keeps each
AliExpress SKU's options as ``Color: Beige / Material: CANVAS``; that is the
only structured record of them on the row. It is used as attributes only
when it is unambiguous for the whole product: every variant has the same
attribute names and no two variants share a combination. Anything else (a
hand-typed label, a missing one, two variants that read the same) falls back
to a single attribute, ``Option``, whose value is the variant's label. A
shopper then still picks between distinct, named choices, which is what
matters; a half-parsed attribute set would let WooCommerce match one choice
to two variations.

**One SKU per variant, derived from its id.** A retried publish finds the
variation it already made by SKU instead of making a second one, the same
way the parent is found by ``dp-<product id>``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.domain.money import normalise_currency
from app.models.product import ProductVariant
from app.services.stock_settings import listed_quantity

#: The attribute used when the labels cannot be read as attributes.
FALLBACK_ATTRIBUTE = "Option"
#: Marks a variation as ours. Variations a merchant added in WordPress have
#: some other SKU, or none, and are never touched.
VARIATION_SKU_PREFIX = "dpv-"
#: WooCommerce's batch endpoints take at most this many objects per request.
BATCH_LIMIT = 100


def variation_sku(variant_id: uuid.UUID) -> str:
    return f"{VARIATION_SKU_PREFIX}{variant_id}"


@dataclass(frozen=True, slots=True)
class VariationTerms:
    """One variant as the store will sell it."""

    variant: ProductVariant
    sku: str
    price: Decimal | None
    currency: str | None
    quantity: int
    #: ``(attribute name, option)`` pairs, in attribute order.
    options: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class VariableTerms:
    #: Attribute name -> every option in use, in first-seen order.
    attributes: tuple[tuple[str, tuple[str, ...]], ...]
    variations: tuple[VariationTerms, ...]

    @property
    def unpriced(self) -> int:
        return sum(1 for v in self.variations if v.price is None or v.price <= 0)

    @property
    def currencies(self) -> set[str | None]:
        return {v.currency for v in self.variations if v.price is not None and v.price > 0}

    @property
    def in_stock(self) -> int:
        return sum(1 for v in self.variations if v.quantity > 0)


def _parse_label(label: str | None) -> tuple[tuple[str, str], ...] | None:
    """``Color: Beige / Material: CANVAS`` -> pairs, or ``None`` if it is
    not written that way."""
    pairs: list[tuple[str, str]] = []
    for part in (label or "").split(" / "):
        name, separator, value = part.partition(": ")
        name, value = name.strip(), value.strip()
        if not separator or not name or not value:
            return None
        pairs.append((name, value))
    names = [name for name, _ in pairs]
    if not pairs or len(set(names)) != len(names):
        return None
    return tuple(pairs)


def _options_by_variant(
    variants: Sequence[ProductVariant],
) -> list[tuple[tuple[str, str], ...]]:
    parsed = [_parse_label(variant.label) for variant in variants]
    if all(p is not None for p in parsed):
        usable = [p for p in parsed if p is not None]
        same_names = len({tuple(name for name, _ in p) for p in usable}) == 1
        if same_names and len(set(usable)) == len(usable):
            return usable

    # Fallback: one attribute, one distinct value per variant.
    seen: dict[str, int] = {}
    out: list[tuple[tuple[str, str], ...]] = []
    for variant in variants:
        base = (variant.label or "").strip() or str(variant.external_variant_id)
        seen[base] = seen.get(base, 0) + 1
        value = base if seen[base] == 1 else f"{base} ({seen[base]})"
        out.append(((FALLBACK_ATTRIBUTE, value),))
    return out


def variable_terms(
    variants: Sequence[ProductVariant], *, publish_quantity: int | None = None
) -> VariableTerms:
    """Every given variant as a variation. The caller passes the live ones.

    Ordered by supplier variant id so the attribute options, and so the
    choices a shopper sees, do not reshuffle between publishes.
    """
    ordered = sorted(variants, key=lambda v: str(v.external_variant_id))
    options = _options_by_variant(ordered)

    attributes: dict[str, list[str]] = {}
    for pairs in options:
        for name, value in pairs:
            values = attributes.setdefault(name, [])
            if value not in values:
                values.append(value)

    return VariableTerms(
        attributes=tuple((name, tuple(values)) for name, values in attributes.items()),
        variations=tuple(
            VariationTerms(
                variant=variant,
                sku=variation_sku(variant.id),
                price=variant.sell_price,
                currency=(
                    normalise_currency(variant.sell_price_currency)
                    if variant.sell_price_currency
                    else None
                ),
                quantity=listed_quantity(variant.stock_quantity, publish_quantity),
                options=pairs,
            )
            for variant, pairs in zip(ordered, options, strict=True)
        ),
    )


def batch_errors(answer: object) -> list[str]:
    """What a ``/variations/batch`` answer refused.

    The endpoint answers 200 even when individual objects fail; each failed
    one comes back as ``{"id": 0, "error": {"code", "message"}}`` in its
    list. Ignoring them would record a listing as synced while a variation
    was never written.
    """
    errors: list[str] = []
    if not isinstance(answer, dict):
        return ["WooCommerce did not return the variations."]
    for key in ("create", "update", "delete"):
        for item in answer.get(key) or []:
            error = item.get("error") if isinstance(item, dict) else None
            if isinstance(error, dict):
                errors.append(str(error.get("message") or error.get("code") or "refused"))
    return errors


__all__ = [
    "BATCH_LIMIT",
    "FALLBACK_ATTRIBUTE",
    "VARIATION_SKU_PREFIX",
    "VariableTerms",
    "VariationTerms",
    "batch_errors",
    "variable_terms",
    "variation_sku",
]
