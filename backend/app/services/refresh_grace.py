"""Short-lived memory of which refresh token replaced which.

Two browser tabs share one refresh cookie. When both renew at the same moment
the second presents a token the first consumed a few hundred milliseconds
earlier, which reuse detection read as theft: every session of the user was
ended (production, 2026-12-23, twice, ten sessions each time).

``refresh_tokens.revoked_at`` cannot tell that case apart on its own, because a
rotation, a sign-out and a "sign out everywhere" all set the same column. This
store records the one extra fact needed: *this token was consumed by a rotation,
and that is the token which replaced it*. ``AuthService.refresh`` only extends
grace while the replacement is still live, so a sign-out in between closes the
window immediately.

**Redis, not a column.** The fact is needed for seconds, and keeping it in Redis
avoids a schema change on the busiest auth table. The accepted cost: a Redis
outage, a flushed session database or an API restart between the two requests
loses the fact, and the second tab is treated as reuse again. That is the
behaviour before this module existed, so the failure direction is the strict
one.

Only SHA-256 fingerprints are stored, never a token.
"""

from __future__ import annotations

from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.core.redis import RedisPurpose, get_redis

logger = get_logger(__name__)

_KEY_PREFIX = "auth:rotated:"


class RotationGraceStore:
    """Remembers a rotation for the length of the grace window."""

    async def remember(self, *, consumed_hash: str, successor_hash: str, ttl_seconds: int) -> None:
        """Record that ``successor_hash`` replaced ``consumed_hash``.

        Never raises: the rotation itself has already happened and must not
        fail because the convenience record could not be written.
        """
        if ttl_seconds <= 0:
            return
        try:
            await get_redis(RedisPurpose.SESSION).set(
                _KEY_PREFIX + consumed_hash, successor_hash, ex=ttl_seconds
            )
        except RedisError as exc:
            logger.warning("refresh_grace_not_recorded", error=str(exc))

    async def successor_of(self, consumed_hash: str) -> str | None:
        """The fingerprint that replaced this token, while the window is open.

        ``None`` on a Redis failure, which the caller handles as reuse. Guessing
        "probably a second tab" during an outage would switch theft detection
        off exactly when nobody is watching.
        """
        try:
            return await get_redis(RedisPurpose.SESSION).get(_KEY_PREFIX + consumed_hash)
        except RedisError as exc:
            logger.warning("refresh_grace_unavailable", error=str(exc))
            return None


__all__ = ["RotationGraceStore"]
