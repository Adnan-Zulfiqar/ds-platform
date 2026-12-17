"""Category batch import API schemas (owner request 2026-12-17)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.integrations.aliexpress.catalog import normalise_product_id
from app.schemas.base import CamelCaseModel

#: Products per page of a category, and the most one batch may hold. The same
#: number on purpose: the merchant can upload exactly one full page.
CATEGORY_IMPORT_PAGE_SIZE = 25
CATEGORY_IMPORT_MAX_BATCH = 25


class SupplierCategoryRead(CamelCaseModel):
    id: int
    name: str
    #: ``None`` for a top-level category.
    parent_id: int | None = None


class CategoryProductRead(CamelCaseModel):
    """A supplier product as listed, before import. A summary: no variants."""

    external_id: str
    title: str | None = None
    image_url: str | None = None
    price: Decimal | None = None
    currency: str | None = None
    orders: int | None = None
    rating: Decimal | None = None
    #: The workspace already has this supplier product.
    already_uploaded: bool = False
    product_id: uuid.UUID | None = None


class CategoryProductPage(CamelCaseModel):
    items: list[CategoryProductRead]
    page: int
    page_size: int
    has_next: bool
    #: Which AliExpress listing answered: the category search or a feed.
    source: Literal["category", "feed"]


class CategoryImportChoice(CamelCaseModel):
    """One ticked product.

    ``title`` and ``image_url`` are only what the page showed, kept to label
    the progress row. The catalogue data is fetched from AliExpress by the
    import itself and never taken from here.
    """

    external_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, max_length=500)
    image_url: str | None = Field(default=None, max_length=2048)

    @field_validator("external_id")
    @classmethod
    def _numeric_id(cls, value: str) -> str:
        identifier = normalise_product_id(value)
        if identifier is None:
            raise ValueError("Not an AliExpress product id.")
        return identifier

    @field_validator("image_url")
    @classmethod
    def _https_only(cls, value: str | None) -> str | None:
        # Rendered as an <img src>; anything but https is dropped, not refused.
        return value if value and value.startswith("https://") else None


class CategoryImportStartRequest(CamelCaseModel):
    store_id: uuid.UUID
    items: list[CategoryImportChoice] = Field(min_length=1, max_length=CATEGORY_IMPORT_MAX_BATCH)

    @model_validator(mode="after")
    def _distinct(self) -> CategoryImportStartRequest:
        ids = [item.external_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("The same product was chosen twice.")
        return self


class CategoryImportItemRead(CamelCaseModel):
    external_id: str
    title: str | None = None
    image_url: str | None = None
    state: str
    product_id: uuid.UUID | None = None
    store_product_id: str | None = None
    admin_url: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class CategoryImportBatchRead(CamelCaseModel):
    batch_id: uuid.UUID
    store_id: uuid.UUID
    total: int
    #: Rows the background task has no more work for.
    completed: int
    finished: bool
    items: list[CategoryImportItemRead]


__all__ = [
    "CATEGORY_IMPORT_MAX_BATCH",
    "CATEGORY_IMPORT_PAGE_SIZE",
    "CategoryImportBatchRead",
    "CategoryImportChoice",
    "CategoryImportItemRead",
    "CategoryImportStartRequest",
    "CategoryProductPage",
    "CategoryProductRead",
    "SupplierCategoryRead",
]
