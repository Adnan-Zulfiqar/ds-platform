"""Category batch import progress (owner request 2026-12-17).

One new tenant-scoped table, ``category_import_items``: one row per product
a merchant chose on the "From a category" page, holding how far it got on
its way to their WooCommerce store. No existing table changes.
``downgrade()`` drops it.

Revision ID: 0059
Revises: 0058
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None

_TABLE = "category_import_items"

#: The columns ``TenantScopedBase`` indexes, as 0047 creates them.
_BASE_INDEXED = ("tenant_id", "created_at", "deleted_at")

_STATES = ("queued", "processing", "uploaded", "needs_attention", "failed", "skipped")


def upgrade() -> None:
    states = ", ".join(f"'{state}'" for state in _STATES)
    op.create_table(
        _TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("store_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("requested_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("external_id", sa.String(128), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(500), nullable=True),
        sa.Column("image_url", sa.String(2048), nullable=True),
        sa.Column("state", sa.String(32), server_default="queued", nullable=False),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("store_product_id", sa.String(64), nullable=True),
        sa.Column("admin_url", sa.String(2048), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(500), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["requested_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="SET NULL"),
        sa.UniqueConstraint(
            "tenant_id",
            "batch_id",
            "external_id",
            name="uq_category_import_items_batch_product",
        ),
        sa.CheckConstraint(f"state IN ({states})", name="ck_category_import_items_state"),
    )
    for column in _BASE_INDEXED:
        op.create_index(f"ix_{_TABLE}_{column}", _TABLE, [column])
    op.create_index(
        "ix_category_import_items_tenant_batch",
        _TABLE,
        ["tenant_id", "batch_id", "position"],
    )


def downgrade() -> None:
    op.drop_index("ix_category_import_items_tenant_batch", table_name=_TABLE)
    for column in _BASE_INDEXED:
        op.drop_index(f"ix_{_TABLE}_{column}", table_name=_TABLE)
    op.drop_table(_TABLE)
