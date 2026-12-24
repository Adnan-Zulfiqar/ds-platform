"""The hourly WooCommerce order import: schedule, fan-out and tenant context.

No broker and no database. What the import does to real rows is covered in
``tests/integration/test_woocommerce_orders_arrive_automatically.py``.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from celery.schedules import crontab
from sqlalchemy.dialects import postgresql

from app.core import context
from app.repositories.tenant import TenantRepository
from app.tasks.integrations import woocommerce as woo_tasks
from app.workers.celery_app import celery_app

pytestmark = pytest.mark.unit


def test_the_import_is_scheduled_hourly_away_from_the_other_tasks() -> None:
    schedule = celery_app.conf.beat_schedule
    entry = schedule["woocommerce-import-orders"]

    assert entry["task"] == "woocommerce.import_orders_all"
    assert entry["task"] in celery_app.tasks
    # Once an hour, at a fixed minute that is not the top of the hour.
    assert entry["schedule"] == crontab(minute="17")
    # Every other entry is an interval counted from beat's start, which is
    # why they fire together. This one must not be one of those.
    others = [e["schedule"] for name, e in schedule.items() if name != "woocommerce-import-orders"]
    assert all(isinstance(other, int) for other in others)


def test_the_per_workspace_task_is_fanned_out_not_scheduled() -> None:
    scheduled = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert "woocommerce.import_orders_one" in celery_app.tasks
    assert "woocommerce.import_orders_one" not in scheduled


def test_one_task_is_queued_per_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    tenants = [uuid.uuid4(), uuid.uuid4()]
    queued: list[str] = []

    def run(coroutine: Any) -> list[uuid.UUID]:
        coroutine.close()
        return tenants

    monkeypatch.setattr(woo_tasks.asyncio, "run", run)
    monkeypatch.setattr(woo_tasks.import_orders_one, "delay", queued.append)

    assert woo_tasks.import_orders_all.run() == {"queued": 2}
    assert queued == [str(tenant) for tenant in tenants]


def test_the_import_runs_under_its_workspace_and_leaves_no_tenant_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    bound: list[uuid.UUID | None] = []

    def run(coroutine: Any) -> dict[str, int]:
        coroutine.close()
        bound.append(context.get_tenant_id())
        return {"stores": 0}

    monkeypatch.setattr(woo_tasks.asyncio, "run", run)

    assert woo_tasks.import_orders_one.run(str(tenant)) == {"stores": 0}
    assert bound == [tenant]
    assert context.get_tenant_id() is None


def test_a_failed_import_still_clears_the_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(coroutine: Any) -> None:
        coroutine.close()
        raise RuntimeError("database is down")

    monkeypatch.setattr(woo_tasks.asyncio, "run", run)

    with pytest.raises(RuntimeError):
        woo_tasks.import_orders_one.run(str(uuid.uuid4()))
    assert context.get_tenant_id() is None


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        return result


async def test_finding_the_workspaces_reads_ids_from_the_tenants_table_only() -> None:
    """The fan-out's one unscoped query. It must not touch a tenant-owned
    table (CLAUDE.md §4) and must return ids, never a row."""
    session = _RecordingSession()

    assert await TenantRepository(session).active_ids() == []  # type: ignore[arg-type]

    sql = str(
        session.statements[-1].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert sql.startswith("SELECT tenants.id \nFROM tenants")
    assert "JOIN" not in sql and "stores" not in sql
    assert "tenants.status IN ('active', 'trial')" in sql
    assert "tenants.deleted_at IS NULL" in sql
