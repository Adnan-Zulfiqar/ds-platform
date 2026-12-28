"""Celery application.

Configured in Phase 0 so that the first real job would be a single task
function rather than an infrastructure project; tasks arrived in Phases 3-5
(integration health checks, catalogue sync, order sync). Getting the
reliability settings right early is much cheaper than discovering them under
production load.

**Broker choice.** RabbitMQ brokers the work and Redis stores results. Redis
alone would be simpler, but Redis is not a durable message broker: a restart can
lose queued work, which for an order-fulfilment job means a customer's order is
silently never placed. RabbitMQ persists queues and acknowledges delivery.
Results are transient status records, so Redis is the right home for those.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from celery import Celery
from celery.schedules import crontab
from celery.signals import (
    setup_logging,
    task_postrun,
    task_prerun,
    worker_init,
    worker_process_init,
    worker_ready,
)

from app.core.config import settings
from app.core.context import RequestContext, clear_context
from app.core.logging import configure_logging, get_logger

logger = get_logger(__name__)

celery_app = Celery("droppilot")


@worker_init.connect
@worker_process_init.connect
def _worker_database(**_: Any) -> None:
    """Every worker process uses a pool-less engine: tasks run on a new event
    loop each time, and a pooled connection cannot cross loops. See
    ``app.database.session.use_null_pool_for_worker``. Both signals: the
    first covers the solo pool and the prefork parent, the second each
    forked child. Idempotent."""
    from app.database.session import use_null_pool_for_worker

    use_null_pool_for_worker()


#: Touched when the worker starts and after every task. The container health
#: check reads its age instead of running ``celery inspect ping``, which
#: imports the whole application (about 11s and a full CPU core, every
#: 30s on 2026-10-10). Beat schedules ``workers.health`` every minute so an
#: idle worker keeps touching it; a worker that stops consuming, or a beat
#: that stops scheduling, both show as "unhealthy" within a few minutes.
WORKER_HEARTBEAT_FILE = Path(
    os.environ.get("CELERY_WORKER_HEARTBEAT_FILE", "/tmp/celery-worker-heartbeat")  # noqa: S108 — tmpfs in the container, not shared
)


def touch_worker_heartbeat(path: Path = WORKER_HEARTBEAT_FILE) -> bool:
    """Best effort: a health file that cannot be written must not fail a
    task, and the health check will report the missing file."""
    try:
        path.touch()
    except OSError as exc:
        logger.warning("worker_heartbeat_not_written", path=str(path), error=str(exc))
        return False
    return True


def _heartbeat_forever(interval_seconds: float) -> None:
    while True:
        touch_worker_heartbeat()
        time.sleep(interval_seconds)


@worker_ready.connect
def _worker_heartbeat_on_ready(**_: Any) -> None:
    """Touch now, then every 30s from a daemon thread in the main worker
    process. The thread proves the process is alive; the ``workers.health``
    beat task and ``task_postrun`` prove it still consumes. With several
    replicas only one receives each beat task, so without the thread an
    idle replica would go stale and be restarted for nothing."""
    touch_worker_heartbeat()
    threading.Thread(
        target=_heartbeat_forever, args=(30.0,), name="worker-heartbeat", daemon=True
    ).start()


celery_app.conf.update(
    broker_url=settings.celery.broker_url,
    result_backend=settings.celery.result_backend,
    # JSON only. Celery's pickle serialiser executes arbitrary code on
    # deserialisation, which turns broker access into remote code execution.
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # Store timestamps as UTC, consistent with the database.
    timezone="UTC",
    enable_utc=True,
    task_default_queue=settings.celery.task_default_queue,
    # Acknowledge after completion rather than on receipt, so a task whose
    # worker is killed mid-run is redelivered instead of lost. This makes
    # at-least-once delivery the contract: every task must be idempotent,
    # because it can legitimately run twice.
    task_acks_late=settings.celery.task_acks_late,
    task_reject_on_worker_lost=True,
    # Fetch one task at a time. The default of 4 lets a single worker hoard a
    # batch of long jobs while its siblings sit idle.
    worker_prefetch_multiplier=settings.celery.worker_prefetch_multiplier,
    # Recycle worker processes periodically to bound memory growth from leaks
    # in long-lived third-party clients.
    worker_max_tasks_per_child=settings.celery.worker_max_tasks_per_child,
    task_soft_time_limit=settings.celery.task_soft_time_limit,
    task_time_limit=settings.celery.task_time_limit,
    # Report STARTED so the UI can distinguish "queued" from "running". Costs
    # one extra backend write per task.
    task_track_started=True,
    result_expires=3600,
    # Fail fast if the broker is unreachable at startup rather than blocking
    # forever with no diagnostic.
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=10,
    # RabbitMQ 4.x rejects transient non-exclusive queues by default
    # (`transient_nonexcl_queues`). Celery's control/event (pidbox) queues
    # used that pattern until 5.7; declare them exclusive so workers can
    # mingle/inspect against RabbitMQ 4 without re-enabling the deprecated
    # broker feature. Exclusive matches pidbox's per-connection lifecycle.
    # Added in Celery 5.6; do not set both *_durable and *_exclusive.
    control_queue_exclusive=True,
    event_queue_exclusive=True,
    # Task modules the worker must import to register them. A task that is
    # defined but never imported by the worker fails at call time with
    # "unregistered task", which is a confusing error to debug.
    #
    # Implementations live in app.tasks (see that package for why it sits
    # beside app.api rather than inside this one).
    imports=(
        "app.tasks.health",
        "app.tasks.integrations.aliexpress",
        "app.tasks.integrations.shopify",
        "app.tasks.integrations.ebay",
        "app.tasks.integrations.woocommerce",
        "app.tasks.billing",
        "app.tasks.supplier_orders",
        "app.tasks.products",
        "app.tasks.category_import",
        "app.tasks.orders",
        "app.tasks.inventory",
        "app.tasks.pricing",
        "app.tasks.automation",
        "app.tasks.shipments",
        "app.tasks.analytics",
        "app.tasks.notifications",
        "app.tasks.ai",
    ),
    # Periodic schedule, executed by a beat process (`celery -A ... beat`).
    # Intervals are deliberately conservative — every scheduled sync spends
    # tenants' supplier quota, and the windows overlap the interval so a missed
    # beat leaves overlap rather than a gap.
    beat_schedule={
        # Keeps the worker's heartbeat file fresh while idle (see
        # WORKER_HEARTBEAT_FILE). Broker-only: no database, no Redis.
        "workers-heartbeat": {
            "task": "workers.health",
            "schedule": 60,
        },
        # Track E3: notification email outbox. Two minutes keeps a failure
        # alert timely; an idle sweep is one indexed query per workspace.
        "notifications-send-emails": {
            "task": "notifications.send_emails",
            "schedule": 60 * 2,
        },
        # B-011 (owner-approved 2026-10-03): eBay order import and a price /
        # stock backstop. Both fan out one task per connected workspace.
        "ebay-import-orders": {
            "task": "ebay.import_orders_all",
            "schedule": 60 * 60,
        },
        "ebay-sweep-price-quantity": {
            "task": "ebay.sweep_price_quantity_all",
            "schedule": 60 * 60 * 6,
        },
        "orders-sync-all": {
            "task": "orders.sync_all",
            "schedule": 60 * 60,  # hourly; the sync window is 2 days
        },
        "orders-refresh-status": {
            "task": "orders.refresh_status",
            "schedule": 60 * 60 * 6,
        },
        "orders-cleanup": {
            "task": "orders.cleanup",
            "schedule": 60 * 60 * 24,
        },
        # No scheduled resync of imported products from AliExpress (owner
        # decision 2026-12-22): a product is imported once and refreshed only
        # when the merchant asks. ``products.sweep_stale`` (every 12h) and
        # ``inventory.sync`` (every 6h) were scheduled here; each spent one
        # supplier call per product per run, and together they exhausted the
        # workspace quota that the order sync below also needs. Both tasks stay
        # registered, so a message already queued is still consumed and either
        # can be sent by hand. ``test_scheduled_product_resync.py`` holds this.
        "pricing-recalculate": {
            "task": "pricing.recalculate",
            "schedule": 60 * 60 * 12,
        },
        # Every five minutes. A merchant watching a progress bar that has
        # stopped needs it to resume in minutes, not hours -- and the sweep is
        # one indexed query when nothing is wrong.
        "pricing-reconcile-applications": {
            "task": "pricing.reconcile_applications",
            "schedule": 60 * 5,
        },
        "ai-reconcile-pipeline-bulk-runs": {
            "task": "ai.reconcile_pipeline_bulk_runs",
            "schedule": 60 * 5,
        },
        # Category batches a deploy, a restart or a time limit left
        # unfinished. Ten minutes: a batch counts as stalled only after 30
        # quiet minutes, so a tighter schedule would find nothing sooner.
        "category-import-sweep": {
            "task": "category_import.sweep",
            "schedule": 60 * 10,
        },
        "automation-run": {
            "task": "automation.run",
            "schedule": 60 * 60,
        },
        "shipment-refresh": {
            "task": "shipment.refresh",
            "schedule": 60 * 60 * 6,
        },
        "analytics-aggregate": {
            "task": "analytics.aggregate",
            "schedule": 60 * 60,
        },
        "cleanup-old-notifications": {
            "task": "cleanup.old_notifications",
            "schedule": 60 * 60 * 24,
        },
        "aliexpress-sweep-health": {
            "task": "integrations.aliexpress.sweep_health_checks",
            "schedule": 60 * 60,
        },
        "shopify-sync-orders": {
            "task": "shopify.sync_orders_all",
            "schedule": 60 * 60,
        },
        # WooCommerce orders, hourly, as the backstop for a webhook that was
        # never registered, was switched off by the store, or was lost. The
        # same run registers missing webhooks. At 17 minutes past by the
        # clock, not "every 3600 s": the interval entries above are all
        # counted from the moment beat started, so they fire together, and
        # this one should not join that burst. They still coincide if beat
        # happens to start at 17 past.
        "woocommerce-import-orders": {
            "task": "woocommerce.import_orders_all",
            "schedule": crontab(minute="17"),
        },
        # Track F (D-017): AliExpress tracking numbers back to the stores.
        # Three hours: a supplier adds tracking days after placing, and each
        # check is one AliExpress call per placed order.
        "supplier-orders-sync-tracking": {
            "task": "supplier_orders.sync_tracking_all",
            "schedule": 60 * 60 * 3,
        },
    },
)

# Explicit routing table.
#
# Queue separation is very hard to retrofit: once every job shares one queue, a
# flood of slow imports blocks time-sensitive order fulfilment behind it.
#
# Integration work goes to its own queue because it is bounded by a third
# party's latency and quota rather than by our own capacity. A supplier having a
# slow morning must not delay anything else.
celery_app.conf.task_routes = {
    "integrations.*": {"queue": "integrations"},
    "shopify.*": {"queue": "integrations"},
}


@setup_logging.connect
def _configure_worker_logging(**_kwargs: Any) -> None:
    """Use the application's structured logging inside workers.

    Without this, Celery installs its own handlers and worker logs arrive in a
    different shape from API logs, breaking any query that spans both.
    """
    configure_logging()


@task_prerun.connect
def _bind_task_context(
    task_id: str | None = None,
    task: Any = None,
    kwargs: dict[str, Any] | None = None,
    **_extra: Any,
) -> None:
    """Restore request context from the task payload.

    Context variables do not cross a process boundary. A task that was enqueued
    during a request carries a ``_context`` entry in its kwargs; rebinding it
    here means worker logs join up with the request that scheduled them, and any
    tenant-scoped repository the task uses is correctly filtered.
    """
    context_payload = (kwargs or {}).get("_context")
    if isinstance(context_payload, dict):
        RequestContext.from_dict(context_payload).bind()

    logger.info(
        "task_started",
        task_id=task_id,
        task_name=getattr(task, "name", None),
    )


@task_postrun.connect
def _worker_heartbeat_after_task(**_: Any) -> None:
    touch_worker_heartbeat()


@task_postrun.connect
def _clear_task_context(
    task_id: str | None = None,
    task: Any = None,
    state: str | None = None,
    **_extra: Any,
) -> None:
    """Clear context when a task finishes.

    Mandatory, not hygiene. Worker processes reuse threads across tasks, so a
    leaked tenant id would silently scope the *next* task to the wrong customer.
    """
    logger.info(
        "task_finished",
        task_id=task_id,
        task_name=getattr(task, "name", None),
        state=state,
    )
    clear_context()


__all__ = ["celery_app"]
