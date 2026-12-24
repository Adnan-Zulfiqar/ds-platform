"""Imported products are not resynced from AliExpress on a schedule.

Owner decision, 2026-12-22: a product is imported once and refreshed only when
the merchant asks. Beat must therefore start no task that fetches products
from the supplier, while the order sync keeps its schedule and the tasks stay
registered for a message already queued or a run sent by hand.
"""

from __future__ import annotations

import pytest

import app.tasks.inventory
import app.tasks.orders
import app.tasks.products  # noqa: F401 — importing registers the tasks
from app.workers.celery_app import celery_app

pytestmark = pytest.mark.unit

#: Every task that refreshes imported products from the supplier, and the
#: fan-outs that queue them.
PRODUCT_RESYNC_TASKS = {
    "products.sweep_stale",
    "products.sync_one",
    "inventory.sync",
    "inventory.sync_one",
}


def _scheduled() -> set[str]:
    return {entry["task"] for entry in celery_app.conf.beat_schedule.values()}


def test_beat_starts_no_product_resync() -> None:
    assert not PRODUCT_RESYNC_TASKS & _scheduled()


def test_the_resync_tasks_stay_registered_for_on_demand_use() -> None:
    assert set(celery_app.tasks) >= PRODUCT_RESYNC_TASKS


def test_the_order_and_tracking_syncs_stay_scheduled() -> None:
    assert {"orders.sync_all", "supplier_orders.sync_tracking_all"} <= _scheduled()
