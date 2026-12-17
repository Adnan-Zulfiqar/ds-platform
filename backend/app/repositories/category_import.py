"""Category batch import data access. Tenant-scoped throughout."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import require_tenant_id
from app.models.category_import import (
    CATEGORY_IMPORT_OPEN_STATES,
    CategoryImportItem,
    CategoryImportItemState,
)
from app.repositories.base import TenantScopedRepository


class CategoryImportItemRepository(TenantScopedRepository[CategoryImportItem]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, CategoryImportItem)

    async def list_for_batch(self, batch_id: uuid.UUID) -> list[CategoryImportItem]:
        query = (
            self._base_query()
            .where(CategoryImportItem.batch_id == batch_id)
            .order_by(CategoryImportItem.position)
        )
        return list((await self.session.execute(query)).scalars())

    async def open_ids(self, batch_id: uuid.UUID) -> list[uuid.UUID]:
        """Rows the task still has work for, in the order they were chosen."""
        query = (
            self._base_query()
            .where(
                CategoryImportItem.batch_id == batch_id,
                CategoryImportItem.state.in_(CATEGORY_IMPORT_OPEN_STATES),
            )
            .order_by(CategoryImportItem.position)
        )
        return [row.id for row in (await self.session.execute(query)).scalars()]

    async def set_state(
        self,
        item_id: uuid.UUID,
        state: CategoryImportItemState,
        *,
        only_if_open: bool = False,
        **values: Any,
    ) -> bool:
        """Move one row to ``state``; returns whether a row changed.

        ``only_if_open`` is for recording a failure: if a second delivery of
        the same task has already finished the product, its result must not
        be overwritten by this delivery's failure.
        """
        now = datetime.now(UTC)
        if state is CategoryImportItemState.PROCESSING:
            values.setdefault("started_at", now)
        else:
            values.setdefault("finished_at", now)
        statement = (
            update(CategoryImportItem)
            .where(
                CategoryImportItem.id == item_id,
                CategoryImportItem.tenant_id == require_tenant_id(),
                CategoryImportItem.deleted_at.is_(None),
            )
            .values(state=state.value, **values)
        )
        if only_if_open:
            statement = statement.where(CategoryImportItem.state.in_(CATEGORY_IMPORT_OPEN_STATES))
        result = await self.session.execute(statement)
        # CursorResult.rowcount; Result's stub does not declare it.
        return bool(getattr(result, "rowcount", 0))


__all__ = ["CategoryImportItemRepository"]
