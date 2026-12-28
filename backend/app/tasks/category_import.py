"""Category batch import background tasks (owner request 2026-12-17).

``category_import.run`` works through one batch. ``category_import.sweep``
settles batches a task left unfinished: a deploy or restart that killed the
worker, a hard time limit, or a broker that was down when the batch was
started.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Coroutine
from typing import Any, TypeVar

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import event

from app.core.context import clear_context, require_tenant_id, set_tenant_id
from app.core.logging import get_logger
from app.database.session import transaction
from app.integrations.aliexpress.exceptions import AliExpressRateLimitError
from app.repositories.tenant import TenantRepository
from app.services.category_import import BatchItemWork, CategoryImportService
from app.workers.base import QUOTA_WAIT_MAX_RETRIES, BaseTask, quota_wait_seconds
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

_T = TypeVar("_T")

#: The task's own limits, in place of the worker's 300 s and 360 s.
#:
#: Measured on production (docs/CATEGORY_BATCH_IMPORT.md): a batch of 25
#: takes a median 266 s, and a product with variants 19.8 s at the 95th
#: percentile, so 25 slow ones are about 500 s. At the default limits an
#: ordinary batch on a slow day was killed part-way. Twenty minutes also
#: leaves room for a few store writes that run to their 180 s timeout.
#:
#: The upper bound is the broker, not the work: the message is acknowledged
#: when the task ends (``task_acks_late``), and RabbitMQ closes the channel
#: of a consumer that holds a delivery unacknowledged for 30 minutes.
SOFT_TIME_LIMIT_SECONDS = 20 * 60
#: Two minutes after the soft limit: long enough to record where the batch
#: stopped and queue the rest.
TIME_LIMIT_SECONDS = 22 * 60

#: A batch nothing has touched for this long has no task alive. It must stay
#: above ``TIME_LIMIT_SECONDS``: a task that is still running has, by then,
#: been killed. The same margin means a store write the dead task had open
#: has ended, so the store's answer about a SKU can be trusted again.
STALE_AFTER_SECONDS = 30 * 60
#: Rows older than this are failed with the reason instead of resumed.
RESUME_WINDOW_SECONDS = 6 * 60 * 60
#: Stalled batches settled per workspace per run. The rest wait ten minutes.
_SWEEP_BATCH_LIMIT = 50


class BatchProgress:
    """The product the task is on, kept outside the event loop.

    When the soft time limit ends the loop, what was running inside it is
    gone; this is how the task still knows which row to close."""

    def __init__(self) -> None:
        self.item_id: uuid.UUID | None = None


def _run(coro: Coroutine[Any, Any, _T]) -> _T:
    """The one place the task starts an event loop; a seam for the tests,
    which already have one running."""
    return asyncio.run(coro)


def _is_a_quota_wait(exc: Exception) -> bool:
    """Whether ``exc`` is AliExpress saying "not now" with a wait attached.

    The wait matters: a refusal that names none gets only the three ordinary
    retries, which this task's twelve-wait budget would not notice running
    out, so it is recorded on the row rather than risk a row left ``queued``
    for good.
    """
    return isinstance(exc, AliExpressRateLimitError) and quota_wait_seconds(exc) is not None


async def _process_item(
    item_id: uuid.UUID, progress: BatchProgress | None = None, *, may_wait: bool = False
) -> str:
    """Import one product, then send it to the store.

    Three short transactions rather than one. The import is committed before
    the store is contacted, so a product the store refuses is still a draft
    the merchant can open; and the result is committed per product, so the
    page shows progress and a redelivered task resumes where this one stopped.

    A failure of the product is recorded on its row and is **not** raised:
    retrying the whole task would not fix a product with several variants or
    a listing AliExpress no longer has. Only a failure to record anything at
    all (the database is unreachable) propagates, and ``BaseTask`` retries.

    The one exception is AliExpress refusing the import because its quota is
    spent. That says nothing about the product, and the next product would be
    refused the same way, so with ``may_wait`` the row goes back to ``queued``
    (only while nothing is imported yet: the import is the step that talks to
    AliExpress, and a row that has a draft has something to show)
    and the refusal is raised: ``BaseTask`` reschedules the task after the
    wait, and the rerun takes up this row and the ones after it. Before
    2026-12-24 the row was recorded as ``failed`` for good and the task went
    on to spend one refused call on every remaining product.

    The soft time limit is not a failure of the product and is not recorded
    as one. It ends the batch; see ``run_category_import``.
    """
    async with transaction() as session:
        work: BatchItemWork | None = await CategoryImportService(session).begin_item(item_id)
    if work is None:
        # Another delivery of this batch has the product, or has finished it.
        return "not_claimed"
    if progress is not None:
        progress.item_id = item_id

    product_id: uuid.UUID | None = None
    try:
        async with transaction() as session:
            product_id = await CategoryImportService(session).import_item(work)
        async with transaction() as session:
            await CategoryImportService(session).upload_item(work, product_id)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:  # recorded on the row; see the docstring
        if may_wait and product_id is None and _is_a_quota_wait(exc):
            async with transaction() as session:
                await CategoryImportService(session).requeue_item(work)
            raise
        async with transaction() as session:
            await CategoryImportService(session).record_failure(work, exc, product_id=product_id)
        outcome = "needs_attention" if product_id is not None else "failed"
    else:
        outcome = "uploaded"
    if progress is not None:
        progress.item_id = None
    return outcome


async def _process_batch(
    tenant_id: uuid.UUID,
    batch_id: uuid.UUID,
    progress: BatchProgress | None = None,
    *,
    may_wait: bool = False,
) -> dict[str, Any]:
    """``may_wait``: whether a spent AliExpress quota ends this run early so
    the task can be rescheduled, rather than failing the product. False once
    the task has no waits left, so a batch always ends with every row in a
    final state instead of ``queued`` for good."""
    set_tenant_id(tenant_id)
    try:
        async with transaction() as session:
            item_ids = await CategoryImportService(session).queued_item_ids(batch_id)
        counts: dict[str, int] = {}
        for item_id in item_ids:
            outcome = await _process_item(item_id, progress, may_wait=may_wait)
            counts[outcome] = counts.get(outcome, 0) + 1
        logger.info("category_import_finished", batch_id=str(batch_id), **counts)
        return {"batch_id": str(batch_id), "processed": len(item_ids), **counts}
    finally:
        clear_context()


async def _stop_at_time_limit(
    tenant_id: uuid.UUID, batch_id: uuid.UUID, item_id: uuid.UUID | None
) -> dict[str, Any]:
    """Close the product that was in hand and count what is left."""
    set_tenant_id(tenant_id)
    try:
        async with transaction() as session:
            service = CategoryImportService(session)
            closed = (
                await service.interrupt_item(item_id, timed_out=True)
                if item_id is not None
                else None
            )
            remaining = len(await service.queued_item_ids(batch_id))
        return {
            "batch_id": str(batch_id),
            "timed_out": True,
            "interrupted": closed,
            "remaining": remaining,
        }
    finally:
        clear_context()


@celery_app.task(
    base=BaseTask,
    bind=True,
    name="category_import.run",
    soft_time_limit=SOFT_TIME_LIMIT_SECONDS,
    time_limit=TIME_LIMIT_SECONDS,
)
def run_category_import(self: Any, tenant_id: str, batch_id: str, **_: Any) -> dict[str, Any]:
    """Work through one batch's products, one at a time.

    Idempotent, as at-least-once delivery requires. A product is taken with
    one conditional UPDATE, so two deliveries of the same batch never work
    on the same product, and a second delivery after the first has finished
    finds nothing queued. A product another delivery left ``processing`` is
    not picked up here: it may still be in that delivery's hands, or its
    upload may have reached the store before the worker died. The sweep
    settles it once the batch has been quiet long enough to know.

    **At the soft time limit** the product in hand is closed with the reason
    (for attention if its draft exists, since the store may have it; failed
    if not), and the rest of the batch is queued as a new task. The limit is
    caught here, outside the event loop, because that is the only place it
    reliably arrives: raised while the loop waits on a socket, it never
    passes through the coroutine that was running. Each such task finishes
    or closes at least one product, so a batch cannot circulate for ever.

    One at a time on purpose. Each product is two AliExpress calls and
    several WooCommerce calls against the merchant's own shared hosting, and
    25 in parallel would be a burst neither asked for.
    """
    tenant, batch = uuid.UUID(tenant_id), uuid.UUID(batch_id)
    progress = BatchProgress()
    try:
        return _run(
            _process_batch(
                tenant,
                batch,
                progress,
                may_wait=self.request.retries < QUOTA_WAIT_MAX_RETRIES,
            )
        )
    except SoftTimeLimitExceeded:
        logger.warning(
            "category_import_time_limit",
            batch_id=batch_id,
            item_id=str(progress.item_id) if progress.item_id else None,
        )
        result = _run(_stop_at_time_limit(tenant, batch, progress.item_id))
        if result["remaining"]:
            _queue(tenant, batch)
        return result


def _queue(tenant_id: uuid.UUID, batch_id: uuid.UUID) -> bool:
    """Send the batch to the queue; a broker outage is logged, not raised.
    The rows stay ``queued`` and the sweep sends the batch again."""
    try:
        run_category_import.delay(str(tenant_id), str(batch_id))
    except Exception as exc:  # broker down; see the docstring
        logger.error(
            "category_import_enqueue_failed", batch_id=str(batch_id), error=type(exc).__name__
        )
        return False
    return True


async def _active_tenants() -> list[uuid.UUID]:
    """Every workspace that could have a batch. The tenants table, not the
    items table: reading unfinished rows across workspaces in one query
    would need a class on the closed list in CLAUDE.md §4."""
    async with transaction() as session:
        return await TenantRepository(session).active_ids()


async def _sweep_tenant(tenant_id: uuid.UUID) -> dict[str, int]:
    """One workspace, under its own context and in its own transaction."""
    set_tenant_id(tenant_id)
    try:
        async with transaction() as session:
            recovery = await CategoryImportService(session).recover_stalled(
                quiet_seconds=STALE_AFTER_SECONDS,
                resume_seconds=RESUME_WINDOW_SECONDS,
                limit=_SWEEP_BATCH_LIMIT,
            )
    finally:
        clear_context()
    # After the commit, so the task finds the rows as they were left.
    requeued = sum(_queue(tenant_id, batch_id) for batch_id in recovery.requeue)
    return {
        "requeued": requeued,
        "resumed": recovery.resumed,
        "needs_attention": recovery.needs_attention,
        "failed": recovery.failed,
    }


async def _sweep() -> dict[str, int]:
    totals = {"requeued": 0, "resumed": 0, "needs_attention": 0, "failed": 0, "errors": 0}
    for tenant_id in await _active_tenants():
        try:
            counts = await _sweep_tenant(tenant_id)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:  # one workspace must not stop the others
            totals["errors"] += 1
            logger.error(
                "category_import_sweep_failed", tenant_id=str(tenant_id), error=type(exc).__name__
            )
            continue
        for key, value in counts.items():
            totals[key] += value
    return totals


@celery_app.task(base=BaseTask, bind=True, name="category_import.sweep")
def sweep_category_imports(self: Any, **_: Any) -> dict[str, int]:
    """Every ten minutes: settle batches that have unfinished products and
    that no task has touched for ``STALE_AFTER_SECONDS``.

    What happens to each product is decided in
    ``CategoryImportService.recover_stalled``. In short: a product nothing
    was sent to the store for is done again while the batch is recent; a
    product whose upload may have reached the store is marked for attention
    and never sent again unasked; anything too old is failed with the reason.

    Idempotent. Every change is a conditional UPDATE on the state it expects,
    and a batch sent to the queue twice is worked on once, because each
    product can be taken by one delivery only.

    One task for all workspaces, not one per workspace: the work per
    workspace is one grouped query, far less than the message that would
    carry it.
    """
    return _run(_sweep())


def queue_after_commit(session: Any, batch_id: uuid.UUID) -> None:
    """Queue the task once the rows are committed. Never before: the task
    would find no rows and finish, leaving the batch queued for good.

    A broker outage is logged, not raised: the commit has already happened
    and the request cannot be failed from here. The rows then stay
    ``queued`` until the sweep sends the batch again.
    """
    tenant_id = require_tenant_id()

    def on_commit(_session: object) -> None:
        _queue(tenant_id, batch_id)

    event.listen(session.sync_session, "after_commit", on_commit, once=True)


__all__ = [
    "RESUME_WINDOW_SECONDS",
    "SOFT_TIME_LIMIT_SECONDS",
    "STALE_AFTER_SECONDS",
    "TIME_LIMIT_SECONDS",
    "queue_after_commit",
    "run_category_import",
    "sweep_category_imports",
]
