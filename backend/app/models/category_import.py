"""Category batch import progress (owner request 2026-12-17).

One row per product the merchant ticked on the "From a category" page. The
row is the unit of work for the background task and the unit of progress the
page shows. There is no parent "batch" table: a batch is the rows that share
a ``batch_id``, and everything the page needs about the batch (how many, how
far along) is a count over them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import TenantScopedBase


class CategoryImportItemState(StrEnum):
    """Where one chosen product is on its way to the store."""

    QUEUED = "queued"
    PROCESSING = "processing"
    #: Imported, and created (or found) in WooCommerce.
    UPLOADED = "uploaded"
    #: Imported as a DropPilot draft, but WooCommerce was not sent it: the
    #: draft is not publishable yet (several variants, no selling price) or
    #: the store refused it. The merchant can open the draft.
    NEEDS_ATTENTION = "needs_attention"
    #: Not imported.
    FAILED = "failed"
    #: Already in the workspace when the batch was started; nothing was done.
    SKIPPED = "skipped"


#: States a batch is not finished in. The task starts ``queued`` rows only.
#: A ``processing`` row belongs to the delivery that took it; if that
#: delivery died, the sweep (``category_import.sweep``) settles the row once
#: the batch has been quiet long enough to know.
CATEGORY_IMPORT_OPEN_STATES = (
    CategoryImportItemState.QUEUED.value,
    CategoryImportItemState.PROCESSING.value,
)

_STATES_SQL = ", ".join(f"'{state.value}'" for state in CategoryImportItemState)


class CategoryImportItem(TenantScopedBase):
    """One AliExpress product chosen for upload to one WooCommerce store.

    ``state`` is a checked string rather than a PostgreSQL enum type: adding
    a state later is then an ordinary constraint change with an ordinary
    downgrade, where ``ALTER TYPE ... ADD VALUE`` cannot be undone.
    """

    __tablename__ = "category_import_items"

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "batch_id",
            "external_id",
            name="uq_category_import_items_batch_product",
        ),
        CheckConstraint(
            f"state IN ({_STATES_SQL})",
            name="ck_category_import_items_state",
        ),
        Index("ix_category_import_items_tenant_batch", "tenant_id", "batch_id", "position"),
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    store_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("stores.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: SET NULL so removing a user does not erase what they started.
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    #: What the merchant saw when ticking the row, so progress can be shown
    #: before (and if) the import produces a product.
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    state: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=CategoryImportItemState.QUEUED.value,
        server_default=CategoryImportItemState.QUEUED.value,
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("products.id", ondelete="SET NULL"),
        nullable=True,
    )
    #: The WooCommerce product's id and its WordPress edit link.
    store_product_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    admin_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = [
    "CATEGORY_IMPORT_OPEN_STATES",
    "CategoryImportItem",
    "CategoryImportItemState",
]
