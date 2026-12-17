"""Pricing rules may price without a freight quote (owner decision 2026-12-17).

Two additive columns, nothing existing changes:

* ``pricing_rules.assume_zero_shipping_when_unknown`` -- false on every
  existing rule, so every existing rule keeps refusing to price a product
  whose shipping cost is unknown.
* ``products.pricing_assumptions`` -- what the last rule calculation assumed
  rather than knew. Empty on every existing product, which is true: nothing
  priced before this could have assumed anything.

``downgrade()`` drops both. A rule that had the option on loses it, and
prices already written under it stay as they are with no record of the
assumption.

Revision ID: 0060
Revises: 0059
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pricing_rules",
        sa.Column(
            "assume_zero_shipping_when_unknown",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    op.add_column(
        "products",
        sa.Column(
            "pricing_assumptions",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("products", "pricing_assumptions")
    op.drop_column("pricing_rules", "assume_zero_shipping_when_unknown")
