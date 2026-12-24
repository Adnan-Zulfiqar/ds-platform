"""Tenant repository.

Deliberately extends :class:`BaseRepository`, not :class:`TenantScopedRepository`.
The tenants table sits above the tenancy boundary — scoping it to the current
tenant would make it impossible to resolve a tenant during request setup, which
is the step that establishes that context in the first place.

Because this repository is unscoped, it is only ever called from tenant
resolution, from platform-administration code paths, and from scheduled jobs
that need the list of workspaces to fan out over (ids only). It must never be
exposed through a customer-facing endpoint.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant import Tenant, TenantStatus
from app.repositories.base import BaseRepository


class TenantRepository(BaseRepository[Tenant]):
    sortable_fields = frozenset({"created_at", "updated_at", "name", "slug", "status"})
    searchable_fields = frozenset({"name", "slug"})

    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Tenant)

    async def get_by_slug(self, slug: str) -> Tenant | None:
        """Resolve a tenant by its subdomain label.

        On the hot path for every request when tenants are addressed by
        subdomain, so ``slug`` is indexed and unique. This result is a strong
        candidate for a short-TTL cache once traffic justifies it.
        """
        query = self._base_query().where(Tenant.slug == slug.lower())
        return (await self.session.execute(query)).scalar_one_or_none()

    async def slug_exists(self, slug: str) -> bool:
        """Check slug availability.

        Queries without the soft-delete filter on purpose: a deleted tenant
        still owns its subdomain, because reissuing it would route the previous
        customer's stale links and webhooks to a different account.
        """
        query = select(Tenant.id).where(Tenant.slug == slug.lower()).limit(1)
        return (await self.session.execute(query)).scalar_one_or_none() is not None

    async def active_ids(self) -> list[uuid.UUID]:
        """Ids of the workspaces a scheduled job should visit: trial and
        active, not suspended or cancelled.

        Ids only. A job that fans out over them enters each workspace's own
        context and reads its data through the scoped repositories, so
        finding the workspaces needs no query on a tenant-owned table.
        """
        query = (
            select(Tenant.id)
            .where(
                Tenant.status.in_((TenantStatus.ACTIVE, TenantStatus.TRIAL)),
                Tenant.deleted_at.is_(None),
            )
            .order_by(Tenant.id)
        )
        return list((await self.session.execute(query)).scalars().all())


__all__ = ["TenantRepository"]
