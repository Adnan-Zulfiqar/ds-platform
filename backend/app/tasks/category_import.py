"""Category batch import background task (owner request 2026-12-17)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Coroutine
from typing import Any, TypeVar

from sqlalchemy import event

from app.core.context import clear_context, require_tenant_id, set_tenant_id
from app.core.logging import get_logger
from app.database.session import transaction
from app.services.category_import import BatchItemWork, CategoryImportService
from app.workers.base import BaseTask
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

_T = TypeVar("_T")


def _run(coro: Coroutine[Any, Any, _T]) -> _T:
    """The one place the task starts an event loop; a seam for the tests,
    which already have one running."""
    return asyncio.run(coro)


async def _process_item(item_id: uuid.UUID) -> str:
    """Import one product, then send it to the store.

    Three short transactions rather than one. The import is committed before
    the store is contacted, so a product the store refuses is still a draft
    the merchant can open; and the result is committed per product, so the
    page shows progress and a redelivered task resumes where this one stopped.

    A failure of the product is recorded on its row and is **not** raised:
    retrying the whole task would not fix a product with several variants or
    a listing AliExpress no longer has. Only a failure to record anything at
    all (the database is unreachable) propagates, and ``BaseTask`` retries.
    """
    async with transaction() as session:
        work: BatchItemWork | None = await CategoryImportService(session).begin_item(item_id)
    if work is None:
        return "missing"

    product_id: uuid.UUID | None = None
    try:
        async with transaction() as session:
            product_id = await CategoryImportService(session).import_item(work)
        async with transaction() as session:
            await CategoryImportService(session).upload_item(work, product_id)
    except Exception as exc:  # recorded on the row; see the docstring
        async with transaction() as session:
            await CategoryImportService(session).record_failure(work, exc, product_id=product_id)
        return "needs_attention" if product_id is not None else "failed"
    return "uploaded"


async def _process_batch(tenant_id: uuid.UUID, batch_id: uuid.UUID) -> dict[str, Any]:
    set_tenant_id(tenant_id)
    try:
        async with transaction() as session:
            item_ids = await CategoryImportService(session).open_item_ids(batch_id)
        counts: dict[str, int] = {}
        for item_id in item_ids:
            outcome = await _process_item(item_id)
            counts[outcome] = counts.get(outcome, 0) + 1
        logger.info("category_import_finished", batch_id=str(batch_id), **counts)
        return {"batch_id": str(batch_id), "processed": len(item_ids), **counts}
    finally:
        clear_context()


@celery_app.task(base=BaseTask, bind=True, name="category_import.run")
def run_category_import(self: Any, tenant_id: str, batch_id: str, **_: Any) -> dict[str, Any]:
    """Work through one batch's products, one at a time.

    Idempotent, as at-least-once delivery requires: only rows still open are
    worked on, the import updates the existing product, and the publisher
    updates the store product it already created (found by its listing, or
    by SKU in the store when the first response was lost). Running it twice
    cannot create a second WooCommerce product.

    One at a time on purpose. Each product is two AliExpress calls and
    several WooCommerce calls against the merchant's own shared hosting, and
    25 in parallel would be a burst neither asked for.
    """
    return _run(_process_batch(uuid.UUID(tenant_id), uuid.UUID(batch_id)))


def queue_after_commit(session: Any, batch_id: uuid.UUID) -> None:
    """Queue the task once the rows are committed. Never before: the task
    would find no rows and finish, leaving the batch queued for good.

    A broker outage is logged, not raised: the commit has already happened
    and the request cannot be failed from here. The rows then stay
    ``queued``; see the known limitations in docs/CATEGORY_BATCH_IMPORT.md.
    """
    tenant_id = require_tenant_id()

    def on_commit(_session: object) -> None:
        try:
            run_category_import.delay(str(tenant_id), str(batch_id))
        except Exception as exc:  # broker down; see the docstring
            logger.error(
                "category_import_enqueue_failed",
                batch_id=str(batch_id),
                error=type(exc).__name__,
            )

    event.listen(session.sync_session, "after_commit", on_commit, once=True)


__all__ = ["queue_after_commit", "run_category_import"]
