"""A Redis client is bound to the event loop it first runs on, and rebuilt
for a different loop (Celery tasks run ``asyncio.run`` per attempt).

No Redis is contacted: ``from_url`` builds a client lazily and only connects
on the first command, which these tests never send.
"""

from __future__ import annotations

import asyncio

import pytest

from app.core import redis as redis_module
from app.core.redis import RedisPurpose, close_redis_clients, get_redis

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_registry() -> None:
    redis_module._clients.clear()


def test_the_same_loop_keeps_the_same_client() -> None:
    async def twice() -> tuple[int, int]:
        return id(get_redis(RedisPurpose.CACHE)), id(get_redis(RedisPurpose.CACHE))

    first, second = asyncio.run(twice())
    assert first == second


def test_a_new_loop_gets_a_new_client() -> None:
    """The failure this prevents: a task retry's second ``asyncio.run`` reusing
    a connection whose loop is closed."""

    async def one() -> int:
        return id(get_redis(RedisPurpose.RATE_LIMIT))

    first = asyncio.run(one())
    second = asyncio.run(one())
    assert first != second


def test_a_client_made_outside_a_loop_is_adopted_by_the_first_loop_then_replaced() -> None:
    outside = get_redis(RedisPurpose.SESSION)

    async def same() -> int:
        return id(get_redis(RedisPurpose.SESSION))

    assert asyncio.run(same()) == id(outside)  # adopted, not rebuilt
    assert asyncio.run(same()) != id(outside)  # a later loop gets its own


def test_purposes_are_independent() -> None:
    async def both() -> tuple[int, int]:
        return id(get_redis(RedisPurpose.CACHE)), id(get_redis(RedisPurpose.RATE_LIMIT))

    cache, rate = asyncio.run(both())
    assert cache != rate


class _RecordingClient:
    """Stands in for a client; records whether it was asked to close."""

    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


def test_closing_drops_another_loops_client_and_still_closes_its_own() -> None:
    """Closing a connection whose loop is gone raises "Event loop is closed",
    which also left every client after it open."""
    stale, own = _RecordingClient(), _RecordingClient()
    dead_loop = asyncio.new_event_loop()
    dead_loop.close()

    async def close() -> None:
        redis_module._clients[RedisPurpose.SESSION] = (dead_loop, stale)  # type: ignore[assignment]
        redis_module._clients[RedisPurpose.CACHE] = (asyncio.get_running_loop(), own)  # type: ignore[assignment]
        await close_redis_clients()

    asyncio.run(close())
    assert not stale.closed
    assert own.closed
    assert redis_module._clients == {}
