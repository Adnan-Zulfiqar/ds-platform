"""A refused AliExpress refresh token must stop being retried.

Live on the owner's stack: ``POST /rest/auth/token/refresh`` answered
``IllegalRefreshToken``, and every scheduled product refresh then repeated the
same call, one per product. These tests pin the two halves of the fix: the
refusal becomes a sticky "needs reconnect" state, and nothing refreshes or
flags products while it lasts. No database and no network.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import SecretStr

from app.core.context import clear_context, set_tenant_id
from app.core.encryption import encrypt
from app.integrations.aliexpress import client as client_module
from app.integrations.aliexpress import service as service_module
from app.integrations.aliexpress.client import AliExpressClient
from app.integrations.aliexpress.exceptions import (
    AliExpressCatalogNotConfiguredError,
    AliExpressNotConnectedError,
    AliExpressReconnectRequiredError,
    AliExpressResponseError,
    AliExpressTimeoutError,
)
from app.integrations.aliexpress.service import AliExpressService
from app.integrations.rate_limiter import RateLimitDecision
from app.models.integration import AliExpressConnection, IntegrationStatus
from app.tasks import products as products_tasks

pytestmark = pytest.mark.unit

TENANT = uuid.UUID("11111111-1111-4111-8111-111111111111")


@pytest.fixture(autouse=True)
def _tenant() -> Any:
    set_tenant_id(TENANT)
    yield
    clear_context()


@pytest.fixture(autouse=True)
def _allow_all_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _allow(self: Any, tenant_id: str) -> RateLimitDecision:
        return RateLimitDecision(allowed=True, remaining=99, retry_after_seconds=0)

    monkeypatch.setattr("app.integrations.rate_limiter.OutboundRateLimiter.acquire", _allow)


def connection(
    *, status: IntegrationStatus = IntegrationStatus.CONNECTED, expires_in: int = -60
) -> AliExpressConnection:
    return AliExpressConnection(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        app_key="app-key",
        encrypted_access_token=encrypt("access"),
        encrypted_refresh_token=encrypt("refresh"),
        token_expiry=datetime.now(UTC) + timedelta(seconds=expires_in),
        status=status,
    )


class DurableSession:
    """Stands in for the independent session the reconnect state is committed on."""

    def __init__(self) -> None:
        self.statements: list[Any] = []
        self.committed = False
        self.closed = False

    async def execute(self, statement: Any) -> None:
        self.statements.append(statement)

    async def commit(self) -> None:
        self.committed = True

    async def close(self) -> None:
        self.closed = True


def service_with(
    monkeypatch: pytest.MonkeyPatch, *, exchange: AsyncMock
) -> tuple[AliExpressService, DurableSession]:
    monkeypatch.setattr(
        AliExpressService, "platform_credentials", staticmethod(lambda: ("app-key", "secret"))
    )
    monkeypatch.setattr(service_module.settings.aliexpress, "catalog_access_token", None)
    durable = DurableSession()
    monkeypatch.setattr(service_module, "session_factory", lambda: durable)
    service = AliExpressService(session=MagicMock())

    async def update(row: AliExpressConnection, **values: Any) -> AliExpressConnection:
        for key, value in values.items():
            setattr(row, key, value)
        return row

    service.connections.update = update  # type: ignore[method-assign]
    fake_client = MagicMock()
    fake_client.exchange_token = exchange
    service.build_client = MagicMock(return_value=fake_client)  # type: ignore[method-assign]
    return service, durable


class TestTheClientNamesTheRefusal:
    async def test_illegal_refresh_token_maps_to_reconnect_required(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"code": "IllegalRefreshToken", "type": "ISP", "message": "refresh token"},
            )

        class _Patched(httpx.AsyncClient):
            def __init__(self, **kwargs: Any) -> None:
                kwargs["transport"] = httpx.MockTransport(handler)
                super().__init__(**kwargs)

        monkeypatch.setattr(client_module.httpx, "AsyncClient", _Patched)
        client = AliExpressClient(app_key="k", app_secret="s", tenant_id=str(TENANT))

        with pytest.raises(AliExpressReconnectRequiredError) as caught:
            await client.exchange_token(
                "https://api-sg.aliexpress.com/rest/auth/token/refresh",
                {"refresh_token": "dead", "grant_type": "refresh_token"},
            )

        assert caught.value.upstream_code == "IllegalRefreshToken"
        assert caught.value.retryable is False


class TestARefusedRefreshIsNotRepeated:
    async def test_the_refusal_marks_the_connection_and_is_committed_separately(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exchange = AsyncMock(
            side_effect=AliExpressReconnectRequiredError(upstream_code="IllegalRefreshToken")
        )
        service, durable = service_with(monkeypatch, exchange=exchange)
        row = connection()

        with pytest.raises(AliExpressReconnectRequiredError):
            await service.refresh_if_needed(row)

        assert row.status is IntegrationStatus.EXPIRED
        assert row.needs_reconnect is True
        # Ours, from the exception catalogue: never upstream text.
        assert row.last_error == AliExpressReconnectRequiredError.message
        # Survives the caller's rollback: written and committed on its own session.
        assert durable.committed is True and durable.closed is True
        assert len(durable.statements) == 2  # lock_timeout, then the update

    async def test_later_calls_are_refused_without_touching_the_network(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exchange = AsyncMock(
            side_effect=AliExpressReconnectRequiredError(upstream_code="IllegalRefreshToken")
        )
        service, _ = service_with(monkeypatch, exchange=exchange)
        row = connection()
        service.connections.get_for_tenant = AsyncMock(return_value=row)  # type: ignore[method-assign]

        for _ in range(25):  # one per product, as a sweep would
            with pytest.raises(AliExpressReconnectRequiredError):
                await service.client_for_catalog()

        assert exchange.await_count == 1

    async def test_any_documented_rejection_of_the_refresh_call_needs_a_reconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exchange = AsyncMock(
            side_effect=AliExpressResponseError("nope", upstream_code="SomeNewRefreshCode")
        )
        service, _ = service_with(monkeypatch, exchange=exchange)
        row = connection()

        with pytest.raises(AliExpressReconnectRequiredError) as caught:
            await service.refresh_if_needed(row)

        assert caught.value.upstream_code == "SomeNewRefreshCode"
        assert row.needs_reconnect is True

    async def test_a_timeout_leaves_the_connection_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, durable = service_with(
            monkeypatch, exchange=AsyncMock(side_effect=AliExpressTimeoutError())
        )
        row = connection()

        with pytest.raises(AliExpressTimeoutError):
            await service.refresh_if_needed(row)

        # A passing outage must not look like a broken connection, or drop the
        # workspace from the scheduled health check (which reads CONNECTED rows).
        assert row.status is IntegrationStatus.CONNECTED
        assert durable.committed is False

    async def test_an_unreadable_answer_is_an_error_not_a_reconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, _ = service_with(
            monkeypatch, exchange=AsyncMock(side_effect=AliExpressResponseError())
        )
        row = connection()

        with pytest.raises(AliExpressResponseError):
            await service.refresh_if_needed(row)

        assert row.status is IntegrationStatus.ERROR

    async def test_a_token_with_life_left_and_no_refresh_token_keeps_working(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exchange = AsyncMock()
        service, _ = service_with(monkeypatch, exchange=exchange)
        row = connection(expires_in=120)  # inside the refresh margin, not expired
        row.encrypted_refresh_token = None

        assert await service.refresh_if_needed(row) is row
        assert row.status is IntegrationStatus.CONNECTED
        exchange.assert_not_awaited()

    async def test_an_expired_token_with_no_refresh_token_needs_a_reconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, _ = service_with(monkeypatch, exchange=AsyncMock())
        row = connection()
        row.encrypted_refresh_token = None

        with pytest.raises(AliExpressReconnectRequiredError):
            await service.refresh_if_needed(row)

        assert row.needs_reconnect is True

    async def test_a_successful_refresh_still_reconnects_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exchange = AsyncMock(
            return_value={"access_token": "new", "refresh_token": "new-r", "expires_in": 3600}
        )
        service, _ = service_with(monkeypatch, exchange=exchange)
        row = connection()

        await service.refresh_if_needed(row)

        assert row.status is IntegrationStatus.CONNECTED
        assert row.is_usable is True


class TestThePreflightTheSweepsUse:
    async def test_needs_reconnect_is_reported_without_a_network_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exchange = AsyncMock()
        service, _ = service_with(monkeypatch, exchange=exchange)
        service.connections.get_for_tenant = AsyncMock(  # type: ignore[method-assign]
            return_value=connection(status=IntegrationStatus.EXPIRED)
        )

        assert await service.catalog_needs_reconnect() is True
        exchange.assert_not_awaited()

    async def test_a_platform_catalog_token_makes_the_merchant_grant_irrelevant(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, _ = service_with(monkeypatch, exchange=AsyncMock())
        monkeypatch.setattr(
            service_module.settings.aliexpress, "catalog_access_token", SecretStr("platform")
        )
        service.connections.get_for_tenant = AsyncMock(  # type: ignore[method-assign]
            side_effect=AssertionError("the merchant connection must not be read")
        )

        assert await service.catalog_needs_reconnect() is False

    async def test_no_connection_at_all_is_not_a_reconnect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, _ = service_with(monkeypatch, exchange=AsyncMock())
        service.connections.get_for_tenant = AsyncMock(return_value=None)  # type: ignore[method-assign]

        assert await service.catalog_needs_reconnect() is False


class TestAProductIsNotBlamedForADeadToken:
    @pytest.mark.parametrize(
        "error",
        [
            AliExpressReconnectRequiredError(),
            AliExpressNotConnectedError(),
            AliExpressCatalogNotConfiguredError(),
        ],
    )
    def test_an_access_failure_does_not_mark_the_product_unavailable(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        marked: list[Any] = []

        async def failing(_pid: uuid.UUID, _tid: uuid.UUID) -> bool:
            raise error

        async def mark(*args: Any) -> None:
            marked.append(args)

        monkeypatch.setattr(products_tasks, "_sync_one", failing)
        monkeypatch.setattr(products_tasks, "_mark_unavailable", mark)

        result = products_tasks.sync_product.run(
            product_id=str(uuid.uuid4()), tenant_id=str(TENANT)
        )

        assert result is False
        assert marked == []
