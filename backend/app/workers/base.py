"""Base task class and enqueue helpers.

Two problems every background job in this platform shares, solved once here:

* **Context propagation.** ``contextvars`` do not survive a process hop, so a
  task enqueued during a request would run with no tenant and no correlation id.
  :func:`enqueue` attaches a serialised context that the worker rebinds.
* **Transient failure.** Marketplace APIs rate-limit and time out constantly.
  :class:`BaseTask` retries with exponential backoff and jitter by default, so
  individual tasks do not each reimplement it. A failure that names its own
  wait (an exhausted supplier quota) is rescheduled after that wait instead.
"""

from __future__ import annotations

import random
from typing import Any

from celery import Task

from app.core.context import RequestContext
from app.core.logging import get_logger

logger = get_logger(__name__)

CONTEXT_KWARG = "_context"

#: Retries allowed when the failure is a quota that reopens at a known time.
#:
#: Far above ``BaseTask.max_retries`` on purpose. Waiting for a quota window is
#: not a fault: three attempts a few seconds apart all land in the same
#: 60-second window, which is how 355 scheduled sync tasks were lost in production
#: (worker logs, 2026-12-21). Bounded all the same, so a quota that never reopens (or a
#: limiter that stays closed because Redis is down) still ends in
#: ``task_failed_permanently`` rather than a task that circulates for ever.
QUOTA_WAIT_MAX_RETRIES = 12

#: Spread added on top of the stated wait. Small: the quota is counted per
#: window, so arriving later in the window gains nothing, and a task that waits
#: longer only loses its place to whatever else is calling the supplier. It
#: exists so several hundred deferred tasks do not hit the broker and the
#: database in the same second.
QUOTA_WAIT_JITTER_SECONDS = 5.0

#: The longest single wait. A supplier may state a ban of hours, and an
#: estimated wait doubles on every refusal, so something has to bound it.
#:
#: Fifteen minutes because a waiting task is a message the worker holds
#: unacknowledged, and RabbitMQ closes a channel whose delivery stays
#: unacknowledged past its ``consumer_timeout`` (30 minutes by default; the
#: figure is RabbitMQ's documentation, not measured on this stack). Half of
#: that leaves room for the task itself to run.
#:
#: Trade-off: a ban stated to last longer than this is asked again every
#: fifteen minutes, up to ``QUOTA_WAIT_MAX_RETRIES`` times, and the task then
#: fails permanently after about three hours rather than waiting the ban out.
QUOTA_WAIT_MAX_SECONDS = 900.0


def quota_wait_seconds(exc: BaseException | None, *, retries: int = 0) -> float | None:
    """The wait a failure asks for, or ``None`` when it names none.

    Read by attribute rather than by type: this module sits below the
    integrations and must not import them, and every rate-limit error in the
    codebase already carries ``retry_after_seconds``.

    A wait the failure marks as an estimate (``retry_after_is_estimate``)
    doubles with each retry already made. The supplier did not say how long
    its limit lasts, so the only evidence is that the previous wait was not
    long enough; asking again at the same interval would put all twelve
    attempts inside twelve minutes of a limit that may last a day.
    """
    wait = getattr(exc, "retry_after_seconds", None)
    if isinstance(wait, bool) or not isinstance(wait, int | float) or wait <= 0:
        return None
    seconds = float(wait)
    if getattr(exc, "retry_after_is_estimate", False) is True:
        # The exponent is bounded: past the cap a larger one changes nothing.
        seconds *= 2 ** min(max(retries, 0), 16)
    return min(seconds, QUOTA_WAIT_MAX_SECONDS)


class BaseTask(Task):
    """Default behaviour for application tasks.

    Tasks are retried automatically on any exception. Combined with
    ``task_acks_late``, delivery is at-least-once, so **every task must be
    idempotent** — running it twice with the same arguments must be
    indistinguishable from running it once. For an order-fulfilment job that
    means checking whether the order was already placed before placing it.
    """

    autoretry_for = (Exception,)
    max_retries = 3

    # Exponential backoff capped at ten minutes. Jitter is essential: without
    # it, a downstream outage causes every failed task to retry in lockstep and
    # hammer the recovering service in synchronised waves.
    retry_backoff = True
    retry_backoff_max = 600
    retry_jitter = True

    def retry(
        self,
        args: Any = None,
        kwargs: Any = None,
        exc: Exception | None = None,
        throw: bool = True,
        eta: Any = None,
        countdown: float | None = None,
        max_retries: int | None = None,
        **options: Any,
    ) -> Any:
        """Reschedule after the wait the failure itself names, when it names one.

        The automatic retry passes an exponential backoff measured in seconds.
        For an exhausted quota that is the wrong clock: the limiter says when
        the window reopens, and any earlier attempt is refused again and spends
        a retry for nothing.

        Trade-off: Celery keeps one retry counter per task, so quota waits and
        ordinary failures share it. A task that has waited for the quota more
        than ``max_retries`` times and then fails for another reason is not
        retried again. Keeping two counters would mean carrying state in the
        message, which is not worth it for a case this narrow.
        """
        wait = quota_wait_seconds(exc, retries=self.request.retries)
        if wait is None or eta is not None:
            return super().retry(
                args=args,
                kwargs=kwargs,
                exc=exc,
                throw=throw,
                eta=eta,
                countdown=countdown,
                max_retries=max_retries,
                **options,
            )
        try:
            return super().retry(
                args=args,
                kwargs=kwargs,
                exc=exc,
                throw=throw,
                countdown=wait + random.uniform(0, QUOTA_WAIT_JITTER_SECONDS),  # noqa: S311 — scheduling spread, not a security decision
                max_retries=max(QUOTA_WAIT_MAX_RETRIES, max_retries or 0),
                **options,
            )
        finally:
            # Celery records a passed ``max_retries`` on the task instance and
            # its automatic retry then reuses it for every later failure in
            # this process. Left in place, one quota wait would quietly give
            # all failures of this task the larger budget.
            self.__dict__.pop("override_max_retries", None)

    def on_failure(
        self,
        exc: Exception,
        task_id: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        einfo: Any,
    ) -> None:
        """Log a task that has exhausted its retries.

        This is the signal that matters operationally — a task failing once is
        noise, a task failing permanently means customer work was dropped and
        should raise an alert.
        """
        logger.error(
            "task_failed_permanently",
            task_id=task_id,
            task_name=self.name,
            error=str(exc),
            error_type=type(exc).__name__,
            retries=self.request.retries,
        )
        super().on_failure(exc, task_id, args, kwargs, einfo)

    def on_retry(
        self,
        exc: Exception,
        task_id: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        einfo: Any,
    ) -> None:
        logger.warning(
            "task_retrying",
            task_id=task_id,
            task_name=self.name,
            error=str(exc),
            retry_number=self.request.retries + 1,
        )
        super().on_retry(exc, task_id, args, kwargs, einfo)


def enqueue(task: Task, *args: Any, **kwargs: Any) -> Any:
    """Schedule a task with the current context attached.

    Always prefer this over ``task.delay(...)``. A task enqueued directly loses
    tenant context, and a tenant-scoped repository inside it will then raise
    rather than silently reading the wrong data — safe, but a needless failure.
    """
    kwargs[CONTEXT_KWARG] = RequestContext.current().to_dict()
    return task.apply_async(args=args, kwargs=kwargs)


__all__ = [
    "CONTEXT_KWARG",
    "QUOTA_WAIT_JITTER_SECONDS",
    "QUOTA_WAIT_MAX_RETRIES",
    "BaseTask",
    "enqueue",
    "quota_wait_seconds",
]
