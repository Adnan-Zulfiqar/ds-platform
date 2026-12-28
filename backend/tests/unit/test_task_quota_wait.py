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
    QUOTA_WAIT_MAX_SECONDS,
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


class TestALimitTheSupplierDidNotTime:
    """AliExpress refused without saying for how long (``AppApiCallLimit``,
    production 2026-12-23). It may be a per-second limit or a daily cap, so
    the wait is an estimate that grows while the refusals continue."""

    @staticmethod
    def refusal() -> AliExpressRateLimitError:
        return AliExpressRateLimitError(retry_after_seconds=60, retry_after_is_estimate=True)

    @pytest.mark.parametrize(
        ("retries", "expected"),
        [(0, 60), (1, 120), (2, 240), (3, 480), (4, 900), (11, 900)],
    )
    def test_each_further_refusal_doubles_the_wait_up_to_the_ceiling(
        self, in_worker: Any, retries: int, expected: int
    ) -> None:
        task = _task_raising(f"quota.estimate.{retries}", self.refusal())
        in_worker(task, retries=retries)

        with pytest.raises(Retry) as raised:
            task.run()

        assert expected <= raised.value.when <= expected + QUOTA_WAIT_JITTER_SECONDS

    def test_twelve_attempts_are_spread_over_hours_not_minutes(self) -> None:
        """The owner's condition: a daily cap is not retried 12 times in
        quick succession. At a flat 60 seconds they would fit in 12 minutes."""
        waits = [
            quota_wait_seconds(self.refusal(), retries=made)
            for made in range(QUOTA_WAIT_MAX_RETRIES)
        ]
        assert all(wait is not None for wait in waits)
        assert sum(wait or 0 for wait in waits) >= 2 * 60 * 60

    def test_it_still_fails_permanently_when_the_waits_run_out(self, in_worker: Any) -> None:
        task = _task_raising("quota.estimate.exhausted", self.refusal())
        in_worker(task, retries=QUOTA_WAIT_MAX_RETRIES)

        with pytest.raises(AliExpressRateLimitError):
            task.run()


def test_a_wait_the_supplier_stated_does_not_grow(in_worker: Any) -> None:
    """The limiter and a stated ban say when to come back; that is not a guess."""
    task = _task_raising(
        "quota.stated.late",
        AliExpressRateLimitError("quota exhausted", retry_after_seconds=41),
    )
    in_worker(task, retries=6)

    with pytest.raises(Retry) as raised:
        task.run()

    assert 41 <= raised.value.when <= 41 + QUOTA_WAIT_JITTER_SECONDS


def test_no_single_wait_outlasts_the_ceiling(in_worker: Any) -> None:
    """A task waiting is a delivery the broker is still holding open."""
    task = _task_raising(
        "quota.stated.long",
        AliExpressRateLimitError("banned", retry_after_seconds=6 * 60 * 60),
    )
    in_worker(task, retries=0)

    with pytest.raises(Retry) as raised:
        task.run()

    assert (
        QUOTA_WAIT_MAX_SECONDS
        <= raised.value.when
        <= QUOTA_WAIT_MAX_SECONDS + QUOTA_WAIT_JITTER_SECONDS
    )


@pytest.mark.parametrize("value", [None, 0, -5, True, "60"])
def test_only_a_positive_number_counts_as_a_stated_wait(value: object) -> None:
    class Failure(Exception):
        retry_after_seconds = value

    assert quota_wait_seconds(Failure()) is None
