"""A refused AliExpress refresh token stops the workspace's supplier work
until it reconnects, and says so once.

Real Postgres (migrations) and the real HTTP pipeline; only the AliExpress
network boundary is replaced. The supplier stub answers the refresh call with
the code seen live on the owner's stack, ``IllegalRefreshToken``, and counts
how often it is asked: the defect was one refresh call per product.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fakeredis import aioredis as fake_aioredis
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import settings
from app.core.context import clear_context, set_tenant_id
from app.integrations.aliexpress import service as service_module
from app.integrations.aliexpress.exceptions import AliExpressReconnectRequiredError
from app.main import create_application
from app.models.integration import AliExpressConnection, IntegrationStatus
from app.models.inventory import InventorySyncRun
from app.models.notification import Notification, NotificationKind
from app.models.order import SyncRunStatus, SyncTrigger
from app.models.product import Product, ProductSource, ProductStatus
from app.services.inventory_sync import InventorySyncService
from app.tasks import inventory as inventory_tasks
from app.tasks import products as products_tasks
from tests.integration.conftest import registration_payload
from tests.integration.test_products import (
    IMPORT_URL,
    PRODUCT_PAYLOAD,
    REAL_PRODUCT_ID,
    auth_header,
    connect_aliexpress,
    connected_tenant,
    patch_aliexpress,
    supplier_handler,
)

pytestmark = pytest.mark.integration

STATUS_URL = "/api/v1/integrations/aliexpress/status"


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> fake_aioredis.FakeRedis:
    redis = fake_aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(service_module, "get_redis", lambda _purpose: redis)
    return redis


@pytest.fixture(autouse=True)
def _allow_outbound(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.rate_limiter import RateLimitDecision

    async def _allow(self: Any, tenant_id: str) -> RateLimitDecision:
        return RateLimitDecision(allowed=True, remaining=99, retry_after_seconds=0)

    monkeypatch.setattr("app.integrations.rate_limiter.OutboundRateLimiter.acquire", _allow)


class DeadGrant:
    """AliExpress after the refresh token stopped being accepted."""

    def __init__(self) -> None:
        self.refresh_calls = 0
        self.product_calls = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if "/auth/token" in str(request.url):
            self.refresh_calls += 1
            return httpx.Response(
                200,
                json={
                    "code": "IllegalRefreshToken",
                    "type": "ISP",
                    "message": "The specified refresh token is invalid or expired",
                    "request_id": "0be5dbcf17",
                },
            )
        self.product_calls += 1
        return httpx.Response(200, json=PRODUCT_PAYLOAD)


async def tenant_of(db_session: AsyncSession) -> uuid.UUID:
    row = (await db_session.execute(sa.select(AliExpressConnection))).scalar_one()
    set_tenant_id(row.tenant_id)
    return row.tenant_id


async def expire_token(db_session: AsyncSession) -> None:
    """The access token lapsed, so the next supplier call must refresh."""
    await db_session.execute(
        sa.update(AliExpressConnection).values(token_expiry=datetime.now(UTC) - timedelta(hours=1))
    )
    await db_session.flush()


async def connection_row(db_session: AsyncSession) -> AliExpressConnection:
    return (
        await db_session.execute(
            sa.select(AliExpressConnection).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def product(
    db_session: AsyncSession, tenant_id: uuid.UUID, external_id: str, **values: Any
) -> Product:
    row = Product(
        tenant_id=tenant_id,
        source=ProductSource.ALIEXPRESS,
        external_id=external_id,
        title=f"Item {external_id}",
        status=ProductStatus.DRAFT,
        stock_quantity=5,
        **values,
    )
    db_session.add(row)
    await db_session.flush()
    return row


async def dead_grant(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, str], uuid.UUID, DeadGrant]:
    headers = await connected_tenant(client, monkeypatch)
    tenant_id = await tenant_of(db_session)
    await expire_token(db_session)
    grant = DeadGrant()
    patch_aliexpress(monkeypatch, grant.handle)
    return headers, tenant_id, grant


def share_session(monkeypatch: pytest.MonkeyPatch, module: Any, session: AsyncSession) -> None:
    """Let a task's own ``transaction()`` see this test's uncommitted rows."""

    @asynccontextmanager
    async def _transaction() -> AsyncGenerator[AsyncSession]:
        yield session

    monkeypatch.setattr(module, "transaction", _transaction)


async def test_a_refused_refresh_is_asked_once_and_the_merchant_is_told_to_reconnect(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers, _, grant = await dead_grant(client, db_session, monkeypatch)

    for _ in range(3):
        response = await client.post(
            IMPORT_URL, json={"externalId": REAL_PRODUCT_ID}, headers=headers
        )
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "aliexpress_reconnect_required"
        assert "Reconnect AliExpress" in response.json()["message"]

    # Three imports, one refresh attempt, no catalogue call with a dead token.
    assert (grant.refresh_calls, grant.product_calls) == (1, 0)

    status = (await client.get(STATUS_URL, headers=headers)).json()
    assert status["connected"] is False
    # `expired` is the state the Integrations card and Home already render as
    # "Reconnect required"; the message is ours, not AliExpress's.
    assert status["connection"]["status"] == "expired"
    assert status["connection"]["lastError"] == AliExpressReconnectRequiredError.message


async def test_reconnecting_clears_the_state(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers, _, _ = await dead_grant(client, db_session, monkeypatch)
    refused = await client.post(IMPORT_URL, json={"externalId": REAL_PRODUCT_ID}, headers=headers)
    assert refused.status_code == 409

    patch_aliexpress(monkeypatch, supplier_handler)
    await connect_aliexpress(client, headers)

    assert (await connection_row(db_session)).status is IntegrationStatus.CONNECTED
    imported = await client.post(IMPORT_URL, json={"externalId": REAL_PRODUCT_ID}, headers=headers)
    assert imported.status_code == 201, imported.text


async def test_a_scheduled_inventory_sync_is_skipped_without_a_run_or_a_call(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tenant_id, grant = await dead_grant(client, db_session, monkeypatch)
    await product(db_session, tenant_id, "100")
    connection = await connection_row(db_session)
    connection.status = IntegrationStatus.EXPIRED
    await db_session.flush()
    share_session(monkeypatch, inventory_tasks, db_session)

    summary = await inventory_tasks._sync_tenant(tenant_id)
    set_tenant_id(tenant_id)  # the task clears the context when it finishes

    assert summary == {"tenant_id": str(tenant_id), "status": "skipped_reconnect_required"}
    assert (grant.refresh_calls, grant.product_calls) == (0, 0)
    assert (await db_session.execute(sa.select(InventorySyncRun))).scalars().all() == []
    assert (await db_session.execute(sa.select(Notification))).scalars().all() == []


async def test_a_sync_that_hits_the_refusal_stops_instead_of_failing_every_product(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tenant_id, grant = await dead_grant(client, db_session, monkeypatch)
    for external_id in ("100", "200", "300"):
        await product(db_session, tenant_id, external_id)

    run = await InventorySyncService(db_session).sync(trigger=SyncTrigger.SCHEDULED)

    assert run.status is SyncRunStatus.FAILED
    assert run.error_code == "aliexpress_reconnect_required"
    assert run.products_seen == 0
    # One refresh attempt for the whole run, not one per product.
    assert grant.refresh_calls == 1
    rows = (await db_session.execute(sa.select(Product))).scalars().all()
    assert {row.status for row in rows} == {ProductStatus.DRAFT}
    assert all(row.last_sync_error is None for row in rows)
    [note] = (await db_session.execute(sa.select(Notification))).scalars().all()
    assert note.kind is NotificationKind.SYNC_FAILED
    assert note.href == "/settings/integrations"
    assert "Reconnect AliExpress" in (note.body or "")
    assert (await connection_row(db_session)).status is IntegrationStatus.EXPIRED


async def test_the_stale_sweep_leaves_out_a_workspace_waiting_for_a_reconnect(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await connected_tenant(client, monkeypatch)
    waiting_tenant = await tenant_of(db_session)
    waiting = await product(db_session, waiting_tenant, "100")
    connection = await connection_row(db_session)
    connection.status = IntegrationStatus.EXPIRED
    await db_session.flush()

    await connected_tenant(client, monkeypatch)
    healthy_tenant = (
        await db_session.execute(
            sa.select(AliExpressConnection.tenant_id).where(
                AliExpressConnection.tenant_id != waiting_tenant
            )
        )
    ).scalar_one()
    set_tenant_id(healthy_tenant)
    healthy = await product(db_session, healthy_tenant, "200")
    share_session(monkeypatch, products_tasks, db_session)

    stale = await products_tasks._find_stale(50)

    assert (healthy.id, healthy_tenant) in stale
    assert (waiting.id, waiting_tenant) not in stale

    # With a platform catalog token the merchant's grant is not used for
    # catalogue calls, so nothing is left out.
    monkeypatch.setattr(
        service_module.settings.aliexpress, "catalog_access_token", SecretStr("platform")
    )
    assert (waiting.id, waiting_tenant) in await products_tasks._find_stale(50)


async def test_a_queued_refresh_for_a_waiting_workspace_does_nothing(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tenant_id, grant = await dead_grant(client, db_session, monkeypatch)
    row = await product(db_session, tenant_id, "100")
    connection = await connection_row(db_session)
    connection.status = IntegrationStatus.EXPIRED
    await db_session.flush()
    share_session(monkeypatch, products_tasks, db_session)

    assert await products_tasks._sync_one(row.id, tenant_id) is False

    set_tenant_id(tenant_id)
    assert (grant.refresh_calls, grant.product_calls) == (0, 0)
    await db_session.refresh(row)
    assert row.status is ProductStatus.DRAFT and row.last_sync_error is None


async def test_a_product_the_supplier_returns_again_stops_being_unavailable(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await connected_tenant(client, monkeypatch)
    first = await client.post(IMPORT_URL, json={"externalId": REAL_PRODUCT_ID}, headers=headers)
    assert first.status_code == 201, first.text
    await db_session.execute(
        sa.update(Product).values(
            status=ProductStatus.UNAVAILABLE, last_sync_error="AliExpress rejected the credentials."
        )
    )

    again = await client.post(IMPORT_URL, json={"externalId": REAL_PRODUCT_ID}, headers=headers)

    assert again.status_code == 201, again.text
    assert again.json()["status"] == "draft"
    assert again.json()["lastSyncError"] is None


async def test_the_reconnect_state_survives_the_failing_request_rolling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real app, real ``get_db_session``: the request that discovers the dead
    grant raises, so its transaction rolls back. If the state lived only
    there, the next product would try the same refresh token again."""
    app = create_application()
    tenant_id: uuid.UUID | None = None
    grant = DeadGrant()
    engine = create_async_engine(settings.database.async_dsn)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            patch_aliexpress(monkeypatch, supplier_handler)
            registered = await client.post("/api/v1/auth/register", json=registration_payload())
            assert registered.status_code == 201, registered.text
            body = registered.json()
            tenant_id = uuid.UUID(body["identity"]["tenant"]["id"])
            headers = auth_header(body)
            await connect_aliexpress(client, headers)
            async with engine.begin() as conn:
                await conn.execute(
                    sa.update(AliExpressConnection)
                    .where(AliExpressConnection.tenant_id == tenant_id)
                    .values(token_expiry=datetime.now(UTC) - timedelta(hours=1))
                )
            patch_aliexpress(monkeypatch, grant.handle)

            for _ in range(2):
                refused = await client.post(
                    IMPORT_URL, json={"externalId": REAL_PRODUCT_ID}, headers=headers
                )
                assert refused.status_code == 409, refused.text
                assert refused.json()["code"] == "aliexpress_reconnect_required"

        assert grant.refresh_calls == 1
        async with engine.connect() as conn:
            status, last_error = (
                await conn.execute(
                    sa.select(AliExpressConnection.status, AliExpressConnection.last_error).where(
                        AliExpressConnection.tenant_id == tenant_id
                    )
                )
            ).one()
        assert status is IntegrationStatus.EXPIRED
        assert last_error == AliExpressReconnectRequiredError.message
    finally:
        clear_context()
        if tenant_id is not None:
            # Committed for real, so the suite's rollback cannot clean it up.
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text("DELETE FROM tenants WHERE id = :id"), {"id": str(tenant_id)}
                )
        await engine.dispose()
