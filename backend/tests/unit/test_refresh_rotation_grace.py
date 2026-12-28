"""Rotation grace: a second tab is tolerated, a replayed token is not.

The grace is a deliberate weakening of reuse detection, so both halves are
pinned here: what it lets through, and everything it must keep refusing. The
service runs against in-memory stand-ins for its repositories, so the whole
decision is exercised without PostgreSQL or Redis. What this cannot show is the
row lock ordering two real transactions; that is stated in
docs/Authentication.md.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.context import clear_context
from app.core.exceptions import InvalidCredentialsError
from app.core.tokens import TokenType, create_refresh_token, decode_token
from app.models.refresh_token import RefreshToken
from app.repositories.refresh_token import RefreshTokenRepository, hash_token
from app.services import refresh_grace
from app.services.auth import AuthService
from app.services.refresh_grace import RotationGraceStore

USER_ID = uuid.uuid4()
TENANT_ID = uuid.uuid4()


class _Tokens:
    """The refresh_tokens table, as a dict keyed by fingerprint."""

    def __init__(self) -> None:
        self.rows: dict[str, RefreshToken] = {}
        self.mass_revocations = 0

    async def get_by_token(self, token: str, *, for_update: bool = False) -> RefreshToken | None:
        return self.rows.get(hash_token(token))

    async def get_by_hash(
        self, token_hash: str, *, for_update: bool = False
    ) -> RefreshToken | None:
        return self.rows.get(token_hash)

    async def create_for_user(
        self, *, user_id: uuid.UUID, token: str, expires_at: datetime
    ) -> RefreshToken:
        row = RefreshToken(user_id=user_id, token_hash=hash_token(token), expires_at=expires_at)
        self.rows[row.token_hash] = row
        return row

    async def revoke_all_for_user(self, user_id: uuid.UUID) -> int:
        self.mass_revocations += 1
        live = [r for r in self.rows.values() if r.user_id == user_id and not r.is_revoked]
        for row in live:
            row.revoke()
        return len(live)


class _Grace:
    """Stands in for Redis. ``available=False`` is an outage."""

    def __init__(self) -> None:
        self.links: dict[str, str] = {}
        self.available = True

    async def remember(self, *, consumed_hash: str, successor_hash: str, ttl_seconds: int) -> None:
        if self.available and ttl_seconds > 0:
            self.links[consumed_hash] = successor_hash

    async def successor_of(self, consumed_hash: str) -> str | None:
        return self.links.get(consumed_hash) if self.available else None


class _Db:
    """The request's database session: counts what would survive a rollback."""

    def __init__(self) -> None:
        self.commits = 0

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1


class _Session:
    """A browser session against the service: one user, one live token."""

    def __init__(self) -> None:
        self.db = _Db()
        self.tokens = _Tokens()
        self.grace = _Grace()
        self.user = SimpleNamespace(
            id=USER_ID,
            tenant_id=TENANT_ID,
            email="ada@example.com",
            is_active=True,
            is_verified=True,
        )
        tenant = SimpleNamespace(id=TENANT_ID, is_active=True)

        async def get_user(_: uuid.UUID) -> Any:
            return self.user

        async def get_tenant(_: uuid.UUID) -> Any:
            return tenant

        async def role_names(_: uuid.UUID) -> frozenset[str]:
            return frozenset({"owner"})

        self.service = AuthService(cast("AsyncSession", self.db))
        fakes: Any = self.service
        fakes.refresh_tokens = self.tokens
        fakes.rotation_grace = self.grace
        fakes.auth_users = SimpleNamespace(get_by_id_unscoped=get_user)
        fakes.tenants = SimpleNamespace(get_by_id=get_tenant)
        fakes.roles = SimpleNamespace(list_role_names_for_user=role_names)

    async def sign_in(self) -> str:
        issued = create_refresh_token(user_id=USER_ID, tenant_id=TENANT_ID)
        await self.tokens.create_for_user(
            user_id=USER_ID, token=issued.token, expires_at=issued.expires_at
        )
        return issued.token

    def row(self, token: str) -> RefreshToken:
        return self.tokens.rows[hash_token(token)]

    def age_rotation(self, token: str, *, seconds: float) -> None:
        """Move the moment ``token`` was consumed into the past."""
        row = self.row(token)
        assert row.revoked_at is not None
        row.revoked_at -= timedelta(seconds=seconds)


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "refresh_reuse_grace_seconds", 10)
    yield _Session()
    clear_context()


class TestSecondTabIsTolerated:
    async def test_a_parallel_refresh_gets_an_access_token_and_no_refresh_token(
        self, browser: _Session
    ) -> None:
        token_a = await browser.sign_in()
        first_tab = await browser.service.refresh(token_a)

        second_tab = await browser.service.refresh(token_a)

        claims = decode_token(second_tab.tokens.access_token, expected_type=TokenType.ACCESS)
        assert claims.user_id == USER_ID
        assert second_tab.tokens.refresh_token is None
        assert first_tab.tokens.refresh_token is not None

    async def test_it_ends_no_session_and_creates_none(self, browser: _Session) -> None:
        token_a = await browser.sign_in()
        first_tab = await browser.service.refresh(token_a)
        assert first_tab.tokens.refresh_token is not None

        await browser.service.refresh(token_a)

        assert browser.tokens.mass_revocations == 0
        assert browser.row(first_tab.tokens.refresh_token).is_usable()
        # A and its replacement, nothing more: the grace must not fork a
        # second long-lived session off the consumed token.
        assert len(browser.tokens.rows) == 2

    async def test_the_winning_tabs_token_still_rotates_normally_afterwards(
        self, browser: _Session
    ) -> None:
        token_a = await browser.sign_in()
        first_tab = await browser.service.refresh(token_a)
        assert first_tab.tokens.refresh_token is not None
        await browser.service.refresh(token_a)

        later = await browser.service.refresh(first_tab.tokens.refresh_token)

        assert later.tokens.refresh_token is not None


class TestReuseIsStillTheft:
    async def assert_theft(self, browser: _Session, token: str) -> None:
        with pytest.raises(InvalidCredentialsError):
            await browser.service.refresh(token)
        assert browser.tokens.mass_revocations == 1
        assert not any(row.is_usable() for row in browser.tokens.rows.values())

    async def test_reuse_after_the_window_ends_every_session(self, browser: _Session) -> None:
        token_a = await browser.sign_in()
        other_device = await browser.sign_in()
        await browser.service.refresh(token_a)
        browser.age_rotation(token_a, seconds=11)

        await self.assert_theft(browser, token_a)
        assert not browser.row(other_device).is_usable()

    async def test_the_revocation_is_committed_before_the_request_fails(
        self, browser: _Session
    ) -> None:
        """The request transaction rolls back when the service raises.

        Without its own commit the mass revocation is undone with it, which is
        what production did: the reuse was logged and no session ended.
        """
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)
        browser.age_rotation(token_a, seconds=11)
        assert browser.db.commits == 0

        await self.assert_theft(browser, token_a)

        assert browser.db.commits == 1

    async def test_a_tolerated_second_tab_commits_nothing_itself(self, browser: _Session) -> None:
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)

        await browser.service.refresh(token_a)

        assert browser.db.commits == 0

    async def test_reuse_just_inside_the_window_is_still_tolerated(self, browser: _Session) -> None:
        """The boundary, so the window cannot quietly grow or vanish."""
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)
        browser.age_rotation(token_a, seconds=8)

        result = await browser.service.refresh(token_a)

        assert result.tokens.refresh_token is None
        assert browser.tokens.mass_revocations == 0

    async def test_a_stale_rotation_record_grants_nothing_once_the_row_is_old(
        self, browser: _Session
    ) -> None:
        """Redis keeping a key past its expiry must not widen the window."""
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)
        browser.age_rotation(token_a, seconds=3600)
        assert hash_token(token_a) in browser.grace.links

        await self.assert_theft(browser, token_a)

    async def test_a_signed_out_token_is_not_revived(self, browser: _Session) -> None:
        token_a = await browser.sign_in()
        await browser.service.logout(token_a)

        await self.assert_theft(browser, token_a)

    async def test_signing_out_after_the_rotation_closes_the_window(
        self, browser: _Session
    ) -> None:
        """A → B, then B is signed out: A must not mint an access token."""
        token_a = await browser.sign_in()
        first_tab = await browser.service.refresh(token_a)
        assert first_tab.tokens.refresh_token is not None
        browser.row(first_tab.tokens.refresh_token).revoke()

        with pytest.raises(InvalidCredentialsError):
            await browser.service.refresh(token_a)

    async def test_signing_out_everywhere_after_the_rotation_closes_the_window(
        self, browser: _Session
    ) -> None:
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)
        await browser.tokens.revoke_all_for_user(USER_ID)
        browser.tokens.mass_revocations = 0

        with pytest.raises(InvalidCredentialsError):
            await browser.service.refresh(token_a)

    async def test_a_replacement_that_was_itself_rotated_closes_the_window(
        self, browser: _Session
    ) -> None:
        """A → B → C: only the token one step back is ever tolerated."""
        token_a = await browser.sign_in()
        first = await browser.service.refresh(token_a)
        assert first.tokens.refresh_token is not None
        await browser.service.refresh(first.tokens.refresh_token)

        await self.assert_theft(browser, token_a)

    async def test_a_replacement_belonging_to_another_user_grants_nothing(
        self, browser: _Session
    ) -> None:
        token_a = await browser.sign_in()
        first_tab = await browser.service.refresh(token_a)
        assert first_tab.tokens.refresh_token is not None
        browser.row(first_tab.tokens.refresh_token).user_id = uuid.uuid4()

        with pytest.raises(InvalidCredentialsError):
            await browser.service.refresh(token_a)

    async def test_a_redis_outage_falls_back_to_treating_reuse_as_theft(
        self, browser: _Session
    ) -> None:
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)
        browser.grace.available = False

        await self.assert_theft(browser, token_a)

    async def test_a_zero_window_switches_the_allowance_off(
        self, browser: _Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings.security, "refresh_reuse_grace_seconds", 0)
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)

        await self.assert_theft(browser, token_a)

    async def test_a_disabled_user_gets_nothing_from_the_window(self, browser: _Session) -> None:
        token_a = await browser.sign_in()
        await browser.service.refresh(token_a)
        browser.user.is_active = False

        with pytest.raises(InvalidCredentialsError):
            await browser.service.refresh(token_a)


class _FakeRedis:
    def __init__(self, *, broken: bool = False) -> None:
        self.values: dict[str, tuple[str, int]] = {}
        self.broken = broken

    async def set(self, key: str, value: str, *, ex: int) -> None:
        if self.broken:
            raise RedisConnectionError("down")
        self.values[key] = (value, ex)

    async def get(self, key: str) -> str | None:
        if self.broken:
            raise RedisConnectionError("down")
        entry = self.values.get(key)
        return entry[0] if entry else None


class TestRotationGraceStore:
    async def test_it_remembers_a_rotation_for_exactly_the_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        redis = _FakeRedis()
        monkeypatch.setattr(refresh_grace, "get_redis", lambda _purpose: redis)
        store = RotationGraceStore()

        await store.remember(consumed_hash="a" * 64, successor_hash="b" * 64, ttl_seconds=10)

        assert await store.successor_of("a" * 64) == "b" * 64
        assert [ttl for _, ttl in redis.values.values()] == [10]
        assert await store.successor_of("c" * 64) is None

    async def test_a_zero_window_records_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        redis = _FakeRedis()
        monkeypatch.setattr(refresh_grace, "get_redis", lambda _purpose: redis)

        await RotationGraceStore().remember(
            consumed_hash="a" * 64, successor_hash="b" * 64, ttl_seconds=0
        )

        assert redis.values == {}

    async def test_a_redis_failure_never_breaks_the_rotation_and_reads_as_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(refresh_grace, "get_redis", lambda _purpose: _FakeRedis(broken=True))
        store = RotationGraceStore()

        await store.remember(consumed_hash="a" * 64, successor_hash="b" * 64, ttl_seconds=10)

        assert await store.successor_of("a" * 64) is None


class _CapturingSession:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return SimpleNamespace(scalar_one_or_none=lambda: None)


async def test_rotation_locks_the_token_row_and_an_ordinary_lookup_does_not() -> None:
    session = _CapturingSession()
    repository = RefreshTokenRepository(cast("AsyncSession", session))

    await repository.get_by_token("token", for_update=True)
    await repository.get_by_token("token")

    locked, plain = (
        str(statement.compile(dialect=postgresql.dialect())) for statement in session.statements
    )
    assert "FOR UPDATE" in locked
    assert "FOR UPDATE" not in plain


def test_the_window_cannot_be_configured_wide() -> None:
    field = type(settings.security).model_fields["refresh_reuse_grace_seconds"]
    limits = {type(m).__name__: m for m in field.metadata}

    assert field.default == 10
    assert limits["Le"].le == 30
