"""A task refused by a supplier quota waits for the quota, not for a backoff.

Found in production (worker logs, 2026-12-21): the automatic retry backed off
for a few seconds, so all three retries landed in the same 60-second quota
window and the task failed permanently while the limiter was saying exactly
when to come back.

No broker: each test pushes the request a worker would have, calls the task,
and reads the ``Retry`` Celery raises to reschedule it.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from celery import Celery
from celery.exceptions import Retry

from app.integrations.aliexpress.exceptions import (
    AliExpressRateLimitError,
    AliExpressTimeoutError,
)
from app.workers.base import (
    QUOTA_WAIT_JITTER_SECONDS,
    QUOTA_WAIT_MAX_RETRIES,
    BaseTask,
    quota_wait_seconds,
)

pytestmark = pytest.mark.unit

_app = Celery("quota-wait-tests")


def _task_raising(name: str, error: Exception) -> Any:
    @_app.task(base=BaseTask, bind=True, name=name)
    def failing(self: Any) -> None:
        raise error

    return failing


@pytest.fixture
def in_worker() -> Iterator[Any]:
    """Run ``task`` as a worker would on its ``retries``-th retry.

    ``is_eager`` makes ``retry`` raise the ``Retry`` it built instead of
    publishing it, so nothing here needs a broker.
    """
    pushed: list[Any] = []

    def push(task: Any, *, retries: int) -> None:
        task.push_request(called_directly=False, is_eager=True, retries=retries)
        pushed.append(task)

    yield push
    for task in pushed:
        task.pop_request()


def test_a_rate_limited_task_is_rescheduled_after_the_quota_reopens(in_worker: Any) -> None:
    task = _task_raising(
        "quota.limited",
        AliExpressRateLimitError("quota exhausted", retry_after_seconds=41),
    )
    in_worker(task, retries=0)

    with pytest.raises(Retry) as raised:
        task.run()

    assert 41 <= raised.value.when <= 41 + QUOTA_WAIT_JITTER_SECONDS


def test_waiting_for_the_quota_outlasts_the_ordinary_retry_budget(in_worker: Any) -> None:
    """Three quota waits used to be the end of the task."""
    task = _task_raising(
        "quota.patient",
        AliExpressRateLimitError("quota exhausted", retry_after_seconds=60),
    )
    assert BaseTask.max_retries < QUOTA_WAIT_MAX_RETRIES
    in_worker(task, retries=BaseTask.max_retries)

    with pytest.raises(Retry):
        task.run()


def test_a_quota_that_never_reopens_still_fails_permanently(in_worker: Any) -> None:
    task = _task_raising(
        "quota.stuck",
        AliExpressRateLimitError("quota exhausted", retry_after_seconds=60),
    )
    in_worker(task, retries=QUOTA_WAIT_MAX_RETRIES)

    with pytest.raises(AliExpressRateLimitError):
        task.run()


def test_an_ordinary_failure_keeps_its_small_budget_after_a_quota_wait(
    in_worker: Any,
) -> None:
    """Celery remembers a per-call ``max_retries`` on the task instance; the
    larger quota budget must not leak into the failures that follow it."""
    errors: list[Exception] = [
        AliExpressRateLimitError("quota exhausted", retry_after_seconds=60),
        AliExpressTimeoutError(),
    ]

    @_app.task(base=BaseTask, bind=True, name="quota.then_timeout")
    def failing(self: Any) -> None:
        raise errors.pop(0)

    in_worker(failing, retries=0)
    with pytest.raises(Retry):
        failing.run()

    in_worker(failing, retries=BaseTask.max_retries)
    with pytest.raises(AliExpressTimeoutError):
        failing.run()


def test_a_failure_that_names_no_wait_keeps_the_exponential_backoff(in_worker: Any) -> None:
    task = _task_raising("quota.unnamed", AliExpressRateLimitError())
    in_worker(task, retries=0)

    with pytest.raises(Retry) as raised:
        task.run()

    # First retry of Celery's jittered exponential backoff: at most one second.
    assert raised.value.when <= 1

    in_worker(task, retries=BaseTask.max_retries)
    with pytest.raises(AliExpressRateLimitError):
        task.run()


@pytest.mark.parametrize("value", [None, 0, -5, True, "60"])
def test_only_a_positive_number_counts_as_a_stated_wait(value: object) -> None:
    class Failure(Exception):
        retry_after_seconds = value

    assert quota_wait_seconds(Failure()) is None
