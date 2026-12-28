"""Category import: the task's time limits, what it does when one is
reached, and the sweep for batches a task left unfinished.

No database and no broker. What the sweep does to real rows is covered in
``tests/integration/test_category_import_api.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.dialects import postgresql

from app.core import context
from app.core.config import settings
from app.core.context import MissingTenantContextError, clear_context, set_tenant_id
from app.models.category_import import CategoryImportItemState
from app.repositories.category_import import CategoryImportItemRepository
from app.repositories.tenant import TenantRepository
from app.services.category_import import (
    IMPORT_INTERRUPTED,
    IMPORT_TIMED_OUT,
    UPLOAD_INTERRUPTED,
)
from app.tasks import category_import as tasks
from app.workers.celery_app import celery_app

pytestmark = pytest.mark.unit


def _sql(statement: Any) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


@pytest.fixture
def tenant() -> Iterator[uuid.UUID]:
    tenant_id = uuid.uuid4()
    set_tenant_id(tenant_id)
    yield tenant_id
    clear_context()


def _recording_session(rowcount: int = 1) -> Any:
    session = MagicMock()
    result = MagicMock()
    result.rowcount = rowcount
    result.scalars.return_value = []
    session.execute = AsyncMock(return_value=result)
    return session


class TestTenantScoping:
    """Every new query and bulk UPDATE names the bound tenant. The UPDATEs
    do not go through ``_base_query``, so each is checked on its own."""

    async def test_stalled_batches_are_looked_for_in_the_bound_workspace_only(
        self, tenant: uuid.UUID
    ) -> None:
        session = _recording_session()
        await CategoryImportItemRepository(session).stalled_batch_ids(quiet_seconds=1800, limit=50)
        sql = _sql(session.execute.await_args.args[0])
        assert f"category_import_items.tenant_id = '{tenant}'" in sql
        assert "category_import_items.deleted_at IS NULL" in sql
        assert "GROUP BY category_import_items.batch_id" in sql
        assert "bool_or(category_import_items.state IN ('queued', 'processing'))" in sql
        assert "max(category_import_items.updated_at) < now() - make_interval" in sql
        assert "LIMIT 50" in sql

    async def test_a_transition_names_the_tenant_and_the_state_it_expects(
        self, tenant: uuid.UUID
    ) -> None:
        session = _recording_session(rowcount=3)
        moved = await CategoryImportItemRepository(session).transition(
            batch_id=uuid.uuid4(),
            from_state=CategoryImportItemState.PROCESSING,
            to_state=CategoryImportItemState.NEEDS_ATTENTION,
            has_draft=True,
            quiet_seconds=1800,
        )
        sql = _sql(session.execute.await_args.args[0])
        assert moved == 3
        assert f"category_import_items.tenant_id = '{tenant}'" in sql
        assert "category_import_items.deleted_at IS NULL" in sql
        assert "category_import_items.state = 'processing'" in sql
        assert "category_import_items.product_id IS NOT NULL" in sql
        assert "category_import_items.updated_at < now() - make_interval" in sql

    async def test_taking_a_product_is_one_update_that_requires_it_to_be_queued(
        self, tenant: uuid.UUID
    ) -> None:
        session = _recording_session(rowcount=0)
        item_id = uuid.uuid4()
        assert await CategoryImportItemRepository(session).claim(item_id) is False
        sql = _sql(session.execute.await_args.args[0])
        assert sql.startswith("UPDATE category_import_items SET")
        assert "state='processing'" in sql
        assert f"category_import_items.id = '{item_id}'" in sql
        assert "category_import_items.state = 'queued'" in sql
        assert f"category_import_items.tenant_id = '{tenant}'" in sql

    async def test_the_task_starts_queued_rows_only(self, tenant: uuid.UUID) -> None:
        session = _recording_session()
        await CategoryImportItemRepository(session).queued_ids(uuid.uuid4())
        sql = _sql(session.execute.await_args.args[0])
        assert "category_import_items.state = 'queued'" in sql
        assert "'processing'" not in sql
        assert f"category_import_items.tenant_id = '{tenant}'" in sql

    @pytest.mark.parametrize("method", ["stalled", "transition", "claim", "touch", "queued"])
    async def test_nothing_runs_without_a_tenant(self, method: str) -> None:
        clear_context()
        repository = CategoryImportItemRepository(_recording_session())
        calls = {
            "stalled": lambda: repository.stalled_batch_ids(quiet_seconds=1, limit=1),
            "transition": lambda: repository.transition(
                item_id=uuid.uuid4(),
                from_state=CategoryImportItemState.QUEUED,
                to_state=CategoryImportItemState.FAILED,
            ),
            "claim": lambda: repository.claim(uuid.uuid4()),
            "touch": lambda: repository.touch_queued(uuid.uuid4()),
            "queued": lambda: repository.queued_ids(uuid.uuid4()),
        }
        with pytest.raises(MissingTenantContextError):
            await calls[method]()

    async def test_a_transition_must_name_a_batch_or_an_item(self, tenant: uuid.UUID) -> None:
        """Without either it would move every matching row in the workspace."""
        with pytest.raises(ValueError, match="batch or an item"):
            await CategoryImportItemRepository(_recording_session()).transition(
                from_state=CategoryImportItemState.QUEUED,
                to_state=CategoryImportItemState.FAILED,
            )

    async def test_the_workspaces_to_sweep_come_from_the_tenants_table_as_ids(self) -> None:
        """The sweep's one unscoped query (CLAUDE.md §4): no tenant-owned
        table, no row."""
        session = MagicMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=result)
        assert await TenantRepository(session).active_ids() == []
        sql = _sql(session.execute.await_args.args[0])
        assert sql.startswith("SELECT tenants.id \nFROM tenants")
        assert "category_import_items" not in sql and "JOIN" not in sql
        assert "tenants.status IN ('active', 'trial')" in sql
        assert "tenants.deleted_at IS NULL" in sql


class TestLimits:
    def test_the_task_has_its_own_limits_well_above_a_normal_batch(self) -> None:
        task = tasks.run_category_import
        assert task.soft_time_limit == tasks.SOFT_TIME_LIMIT_SECONDS == 20 * 60
        assert task.time_limit == tasks.TIME_LIMIT_SECONDS == 22 * 60
        # The measured median batch is 266 s; the worker default was 300 s.
        assert task.soft_time_limit > settings.celery.task_soft_time_limit
        assert task.soft_time_limit >= 4 * 266

    def test_there_is_time_after_the_soft_limit_to_record_where_it_stopped(self) -> None:
        assert tasks.TIME_LIMIT_SECONDS - tasks.SOFT_TIME_LIMIT_SECONDS >= 60

    def test_the_task_ends_before_rabbitmq_gives_up_on_its_delivery(self) -> None:
        """Acknowledged late, so the delivery is unacknowledged for as long
        as the task runs; RabbitMQ's consumer timeout is 30 minutes."""
        assert tasks.TIME_LIMIT_SECONDS < 30 * 60

    def test_a_batch_is_stalled_only_after_any_task_on_it_has_been_killed(self) -> None:
        assert tasks.STALE_AFTER_SECONDS > tasks.TIME_LIMIT_SECONDS
        assert tasks.RESUME_WINDOW_SECONDS > tasks.STALE_AFTER_SECONDS

    def test_the_reasons_fit_the_column_and_say_what_to_do(self) -> None:
        for code, message in (UPLOAD_INTERRUPTED, IMPORT_INTERRUPTED, IMPORT_TIMED_OUT):
            assert len(code) <= 64 and len(message) <= 500
        assert "not created a second time" in UPLOAD_INTERRUPTED[1]
        assert "Nothing was sent to the store" in IMPORT_INTERRUPTED[1]
        assert "Nothing was sent to the store" in IMPORT_TIMED_OUT[1]


class _Service:
    """Stands in for ``CategoryImportService`` inside ``_process_item``."""

    raises: BaseException = SoftTimeLimitExceeded()
    recorded: ClassVar[list[Any]] = []

    def __init__(self, _session: Any) -> None:
        pass

    async def begin_item(self, item_id: uuid.UUID) -> Any:
        return SimpleNamespace(item_id=item_id)

    async def import_item(self, _work: Any) -> uuid.UUID:
        raise self.raises

    async def record_failure(self, work: Any, exc: Exception, **_: Any) -> None:
        self.recorded.append((work.item_id, type(exc).__name__))


@asynccontextmanager
async def _no_transaction() -> AsyncIterator[None]:
    yield None


class TestSoftTimeLimit:
    @pytest.fixture(autouse=True)
    def _fakes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _Service.recorded = []
        monkeypatch.setattr(tasks, "CategoryImportService", _Service)
        monkeypatch.setattr(tasks, "transaction", _no_transaction)

    async def test_the_limit_is_not_recorded_as_the_products_failure(self) -> None:
        """Before, ``except Exception`` took the time limit for a failed
        product, recorded it, and went on to the next product."""
        _Service.raises = SoftTimeLimitExceeded()
        progress = tasks.BatchProgress()
        item_id = uuid.uuid4()

        with pytest.raises(SoftTimeLimitExceeded):
            await tasks._process_item(item_id, progress)

        assert _Service.recorded == []
        # The task still knows which product it had in hand.
        assert progress.item_id == item_id

    async def test_an_ordinary_failure_is_still_recorded_and_not_raised(self) -> None:
        _Service.raises = RuntimeError("store said no")
        progress = tasks.BatchProgress()
        item_id = uuid.uuid4()

        assert await tasks._process_item(item_id, progress) == "failed"
        assert _Service.recorded == [(item_id, "RuntimeError")]
        assert progress.item_id is None

    @pytest.mark.parametrize(("remaining", "requeued"), [(3, 1), (0, 0)])
    def test_the_task_closes_the_product_in_hand_and_queues_only_what_is_left(
        self, monkeypatch: pytest.MonkeyPatch, remaining: int, requeued: int
    ) -> None:
        tenant_id, batch_id, item_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        stopped: list[tuple[Any, ...]] = []
        queued: list[tuple[str, ...]] = []

        async def process(
            _tenant: Any, _batch: Any, progress: tasks.BatchProgress, **_: Any
        ) -> None:
            progress.item_id = item_id
            raise SoftTimeLimitExceeded()

        async def stop(*args: Any) -> dict[str, Any]:
            stopped.append(args)
            return {"timed_out": True, "interrupted": "needs_attention", "remaining": remaining}

        monkeypatch.setattr(tasks, "_process_batch", process)
        monkeypatch.setattr(tasks, "_stop_at_time_limit", stop)
        monkeypatch.setattr(tasks.run_category_import, "delay", lambda *a: queued.append(a))

        # Returned, not raised: raising would make BaseTask retry the batch
        # from the top on its ordinary backoff.
        result = tasks.run_category_import.run(str(tenant_id), str(batch_id))

        assert result["timed_out"] is True
        assert stopped == [(tenant_id, batch_id, item_id)]
        assert len(queued) == requeued
        if requeued:
            assert queued == [(str(tenant_id), str(batch_id))]


class TestSweepTask:
    def test_it_is_registered_and_scheduled_every_ten_minutes(self) -> None:
        entry = celery_app.conf.beat_schedule["category-import-sweep"]
        assert entry == {"task": "category_import.sweep", "schedule": 600}
        assert tasks.sweep_category_imports.name == "category_import.sweep"
        assert "category_import.sweep" in celery_app.tasks
        # Often enough that a stalled batch is found soon after it qualifies.
        assert entry["schedule"] < tasks.STALE_AFTER_SECONDS

    async def test_each_workspace_has_its_own_context_and_one_failing_does_not_stop_the_rest(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        good, broken, also_good = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        bound: list[uuid.UUID | None] = []
        queued: list[tuple[str, ...]] = []
        batch_id = uuid.uuid4()

        class Service:
            def __init__(self, _session: Any) -> None:
                pass

            async def recover_stalled(self, **limits: int) -> Any:
                bound.append(context.get_tenant_id())
                assert limits["quiet_seconds"] == tasks.STALE_AFTER_SECONDS
                assert limits["resume_seconds"] == tasks.RESUME_WINDOW_SECONDS
                if context.get_tenant_id() == broken:
                    raise RuntimeError("database hiccup")
                return SimpleNamespace(requeue=[batch_id], resumed=1, needs_attention=2, failed=3)

        async def tenants() -> list[uuid.UUID]:
            return [good, broken, also_good]

        monkeypatch.setattr(tasks, "CategoryImportService", Service)
        monkeypatch.setattr(tasks, "transaction", _no_transaction)
        monkeypatch.setattr(tasks, "_active_tenants", tenants)
        monkeypatch.setattr(tasks.run_category_import, "delay", lambda *a: queued.append(a))

        totals = await tasks._sweep()

        assert bound == [good, broken, also_good]
        assert totals == {
            "requeued": 2,
            "resumed": 2,
            "needs_attention": 4,
            "failed": 6,
            "errors": 1,
        }
        assert queued == [(str(good), str(batch_id)), (str(also_good), str(batch_id))]
        # No tenant is left bound for whatever the worker runs next.
        assert context.get_tenant_id() is None

    async def test_a_broker_outage_while_requeueing_is_counted_not_raised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def down(*_args: Any) -> None:
            raise ConnectionError("broker unreachable")

        monkeypatch.setattr(tasks.run_category_import, "delay", down)
        assert tasks._queue(uuid.uuid4(), uuid.uuid4()) is False
