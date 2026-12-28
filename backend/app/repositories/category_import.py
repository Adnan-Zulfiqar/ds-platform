"""Category batch import data access. Tenant-scoped throughout."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import require_tenant_id
from app.models.category_import import (
    CATEGORY_IMPORT_OPEN_STATES,
    CategoryImportItem,
    CategoryImportItemState,
)
from app.repositories.base import TenantScopedRepository


def _seconds_ago(seconds: int) -> Any:
    """A moment in the past by the database's clock, which also wrote the
    ``created_at`` and ``updated_at`` it is compared with."""
    return func.now() - func.make_interval(0, 0, 0, 0, 0, 0, seconds)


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

    async def queued_ids(self, batch_id: uuid.UUID) -> list[uuid.UUID]:
        """Rows the task may start, in the order they were chosen.

        ``processing`` rows are not among them. One is either being worked
        on by another delivery of the task right now, or was left by a
        worker that died, and from here the two look the same. The sweep
        tells them apart by how long the batch has been quiet.
        """
        query = (
            self._base_query()
            .where(
                CategoryImportItem.batch_id == batch_id,
                CategoryImportItem.state == CategoryImportItemState.QUEUED.value,
            )
            .order_by(CategoryImportItem.position)
        )
        return [row.id for row in (await self.session.execute(query)).scalars()]

    async def claim(self, item_id: uuid.UUID) -> bool:
        """Take one ``queued`` row for this delivery; ``False`` if it is no
        longer ``queued``.

        One conditional UPDATE, so of two deliveries working through the
        same batch only one gets each product. Without it both would import
        and upload it at the same moment, each finding nothing in the store
        under its SKU, and the store would end up with two.
        """
        return bool(
            await self.transition(
                item_id=item_id,
                from_state=CategoryImportItemState.QUEUED,
                to_state=CategoryImportItemState.PROCESSING,
                started_at=datetime.now(UTC),
                finished_at=None,
            )
        )

    async def stalled_batch_ids(self, *, quiet_seconds: int, limit: int) -> list[uuid.UUID]:
        """Batches with unfinished rows that nothing has touched for a while.

        ``updated_at`` is set by the database on every change to a row, so
        the newest one in a batch is when a task last did anything to it. A
        task that is alive changes a row at least once per product.
        """
        scope = self._base_query().whereclause
        last_change = func.max(CategoryImportItem.updated_at)
        query = select(CategoryImportItem.batch_id)
        if scope is not None:
            query = query.where(scope)
        query = (
            query.group_by(CategoryImportItem.batch_id)
            .having(
                func.bool_or(CategoryImportItem.state.in_(CATEGORY_IMPORT_OPEN_STATES)),
                last_change < _seconds_ago(quiet_seconds),
            )
            .order_by(last_change)
            .limit(limit)
        )
        return list((await self.session.execute(query)).scalars())

    async def transition(
        self,
        *,
        from_state: CategoryImportItemState,
        to_state: CategoryImportItemState,
        batch_id: uuid.UUID | None = None,
        item_id: uuid.UUID | None = None,
        has_draft: bool | None = None,
        quiet_seconds: int | None = None,
        created_within_seconds: int | None = None,
        created_before_seconds: int | None = None,
        **values: Any,
    ) -> int:
        """Move the rows that are still in ``from_state`` and match; returns
        how many moved.

        The state is part of the WHERE, not read first: a row a task
        finished a moment ago no longer matches, so its result is never
        overwritten by a decision made from an older look at it.
        """
        if batch_id is None and item_id is None:
            raise ValueError("transition() needs a batch or an item.")
        statement = update(CategoryImportItem).where(
            CategoryImportItem.tenant_id == require_tenant_id(),
            CategoryImportItem.deleted_at.is_(None),
            CategoryImportItem.state == from_state.value,
        )
        if batch_id is not None:
            statement = statement.where(CategoryImportItem.batch_id == batch_id)
        if item_id is not None:
            statement = statement.where(CategoryImportItem.id == item_id)
        if has_draft is not None:
            draft = CategoryImportItem.product_id
            statement = statement.where(draft.is_not(None) if has_draft else draft.is_(None))
        if quiet_seconds is not None:
            statement = statement.where(CategoryImportItem.updated_at < _seconds_ago(quiet_seconds))
        if created_within_seconds is not None:
            statement = statement.where(
                CategoryImportItem.created_at >= _seconds_ago(created_within_seconds)
            )
        if created_before_seconds is not None:
            statement = statement.where(
                CategoryImportItem.created_at < _seconds_ago(created_before_seconds)
            )
        result = await self.session.execute(statement.values(state=to_state.value, **values))
        # CursorResult.rowcount; Result's stub does not declare it.
        return int(getattr(result, "rowcount", 0) or 0)

    async def touch_queued(self, batch_id: uuid.UUID) -> int:
        """Mark a batch's ``queued`` rows as just looked at; returns how many
        there are.

        The sweep calls this when it sends the batch to the queue again. The
        batch then counts as active, so it is sent once per quiet period and
        not on every run while the message waits behind a busy queue.
        """
        return await self.transition(
            batch_id=batch_id,
            from_state=CategoryImportItemState.QUEUED,
            to_state=CategoryImportItemState.QUEUED,
            updated_at=func.now(),
        )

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
