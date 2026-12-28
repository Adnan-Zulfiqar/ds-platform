"""Category batch import: browse an AliExpress category, upload a page of it
to a WooCommerce store as WooCommerce drafts (owner request 2026-12-17).

Deliberately thin. It adds no import logic and no publish logic of its own:
a chosen product goes through ``ProductImportService.import_product`` (so the
workspace's pricing rules and stock setting apply exactly as for a single
import) and then ``WooCommercePublishService.publish(as_draft=True)``. What
this module owns is the listing, the "already here" marking, and the
per-product progress rows.

**The category listing is unverified against a live AliExpress answer.** See
the note above ``parse_text_search`` in ``app.integrations.aliexpress.catalog``
and ``docs/CATEGORY_BATCH_IMPORT.md``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, NotFoundError, ValidationError
from app.integrations.aliexpress.catalog import (
    Category,
    SearchPage,
    SearchProduct,
    parse_categories,
    parse_feed_names,
    parse_text_search,
    text_search_refused,
    text_search_status,
)
from app.integrations.aliexpress.exceptions import (
    AliExpressAuthError,
    AliExpressCatalogNotConfiguredError,
    AliExpressCategorySearchUnavailableError,
    AliExpressError,
    AliExpressNotConnectedError,
)
from app.integrations.aliexpress.service import AliExpressService
from app.integrations.woocommerce.publish import WooCommercePublishService
from app.models.category_import import CategoryImportItem, CategoryImportItemState
from app.models.product import ProductSource
from app.models.store import Store, StorePlatform, StoreStatus
from app.repositories.category_import import CategoryImportItemRepository
from app.repositories.product import ProductRepository
from app.repositories.store import StoreRepository
from app.schemas.category_import import CATEGORY_IMPORT_PAGE_SIZE, CategoryImportChoice
from app.services.base import BaseService
from app.services.import_destination import ImportDestinationService
from app.services.product_import import ProductImportService

_CATEGORY_METHOD = "aliexpress.ds.category.get"
_FEED_NAMES_METHOD = "aliexpress.ds.feedname.get"
_SEARCH_METHOD = "aliexpress.ds.text.search"

#: Phase 3.7, live: the search answers ``NGSELECTION_SEARCH_ERROR`` without a
#: ``sortBy``. Most-ordered first is also what a merchant picking products
#: from a category wants to see.
_SEARCH_SORT = "orders,desc"

#: Measured live 2026-12-18: the search never returns more than this many
#: products per page, whatever ``pageSize`` asks for (21, 24 and 25 all gave
#: 20; 50 was refused).
_SEARCH_PAGE_MAX = 20

#: The refusal a top-level category gets without a keyword (measured live).
_NEEDS_KEYWORD = "RECOMMEND_ERROR"

#: Failures that are about the workspace's access to AliExpress, not about
#: the category search. They keep their own code and message (reconnect,
#: connect, ask the operator) instead of being reported as "search
#: unavailable", which would send the merchant to a feed that fails the same
#: way.
_ACCESS_ERRORS = (
    AliExpressAuthError,
    AliExpressNotConnectedError,
    AliExpressCatalogNotConfiguredError,
)

_UNEXPECTED_MESSAGE = "Something went wrong with this product. Nothing was sent to the store."

#: A product whose upload was cut short after its draft was saved. Whether
#: the store received it is not known from here, so it is not sent again
#: unasked. Sending it again by hand is safe: the publisher looks the product
#: up in the store by SKU before it creates anything.
UPLOAD_INTERRUPTED = (
    "upload_interrupted",
    "The upload to your store was interrupted before the store confirmed it, so the "
    "store may or may not have this product. The draft is saved here. Check the store, "
    "then open the draft and send it to WooCommerce. If the store already has the "
    "product it is updated, not created a second time.",
)
#: A product that was never imported, in a batch too old to pick up again.
IMPORT_INTERRUPTED = (
    "import_interrupted",
    "This product was not imported. The import was interrupted before it reached this "
    "product and was not resumed in time. Nothing was sent to the store. Start the "
    "import again to add it.",
)
#: A product the task was still importing when it ran out of time.
IMPORT_TIMED_OUT = (
    "import_timed_out",
    "This product was not imported. The import ran out of time while working on it. "
    "Nothing was sent to the store. Start the import again to add it.",
)


@dataclass(frozen=True, slots=True)
class ListedProduct:
    external_id: str
    title: str | None
    image_url: str | None
    price: Decimal | None
    currency: str | None
    orders: int | None
    rating: Decimal | None
    already_uploaded: bool
    product_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class ListedPage:
    items: list[ListedProduct]
    page: int
    page_size: int
    has_next: bool
    source: str


@dataclass(frozen=True, slots=True)
class StalledRecovery:
    """What one sweep of a workspace decided."""

    #: Batches that still have ``queued`` rows and need a task.
    requeue: list[uuid.UUID]
    #: Rows put back to ``queued``, marked for attention, and failed.
    resumed: int
    needs_attention: int
    failed: int


@dataclass(frozen=True, slots=True)
class BatchItemWork:
    """What the task needs to carry between one row's transactions."""

    item_id: uuid.UUID
    external_id: str
    store_id: uuid.UUID
    requested_by_user_id: uuid.UUID | None


def _failure(exc: Exception) -> tuple[str, str]:
    """A stable code and a message safe to show the merchant.

    An ``AppError`` carries a message written for the merchant. Anything else
    is a bug or an outage whose text was never meant for a screen.
    """
    if isinstance(exc, AppError):
        blockers = str(exc.details.get("blocker_codes") or "") if exc.details else ""
        code = blockers.split(",")[0] if blockers else exc.code
        return code[:64], exc.message[:500]
    return "unexpected_error", _UNEXPECTED_MESSAGE


class CategoryImportService(BaseService):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)
        self.items = CategoryImportItemRepository(session)
        self.products = ProductRepository(session)
        self.stores = StoreRepository(session)
        self.integration = AliExpressService(session)
        self.destinations = ImportDestinationService(session)

    # -- Browsing -----------------------------------------------------------

    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        client = await self.integration.client_for_catalog()
        return await client.call(method, params)

    async def categories(self) -> list[Category]:
        """Every AliExpress category that has an id and a name."""
        payload = await self._call(_CATEGORY_METHOD, {})
        return [
            category
            for category in parse_categories(payload)
            if category.category_id is not None and category.category_name
        ]

    async def feed_names(self) -> list[str]:
        return parse_feed_names(await self._call(_FEED_NAMES_METHOD, {}))

    async def woocommerce_store(self, store_id: uuid.UUID) -> Store:
        store = await self.stores.get_by_id(store_id)
        if store is None or store.platform is not StorePlatform.WOOCOMMERCE:
            # One answer for "not yours" and "not WooCommerce": neither
            # confirms that the id exists.
            raise NotFoundError("WooCommerce store not found.")
        return store

    async def browse(
        self,
        *,
        store_id: uuid.UUID,
        page: int,
        category_id: int | None = None,
        feed_name: str | None = None,
    ) -> ListedPage:
        """One page of a category (or of a feed), marked against the workspace.

        Country and currency come from the destination store, the same way
        the import that follows will resolve them, so the prices listed are
        the prices the import will see.
        """
        if (category_id is None) == (feed_name is None):
            raise ValidationError("Choose a category or a feed.")
        await self.woocommerce_store(store_id)
        country = await self.destinations.resolve(ship_to_country=None, store_id=store_id)
        currency, _source = await self.destinations.resolve_currency(
            currency=None, ship_to_country=country, store_id=store_id
        )

        if feed_name is not None:
            rows = await ProductImportService(self.session).browse_feed(
                feed_name=feed_name,
                page=page,
                page_size=CATEGORY_IMPORT_PAGE_SIZE,
                country=country,
                currency=currency,
            )
            found = [
                (
                    str(row["external_id"]),
                    row.get("title"),
                    row.get("image_url"),
                    row.get("price"),
                    row.get("currency"),
                    row.get("orders"),
                    None,
                )
                for row in rows
            ]
            # The feed call here does not return a total.
            has_next = len(found) >= CATEGORY_IMPORT_PAGE_SIZE
            source = "feed"
        else:
            assert category_id is not None  # narrowed by the check above
            found, has_next = await self._search_category(
                category_id=category_id, page=page, country=country, currency=currency
            )
            source = "category"

        existing = await self.products.existing_external_ids(
            source=ProductSource.ALIEXPRESS,
            external_ids=[row[0] for row in found],
        )
        return ListedPage(
            items=[
                ListedProduct(
                    external_id=external_id,
                    title=title,
                    image_url=image_url,
                    price=price,
                    currency=row_currency,
                    orders=orders,
                    rating=rating,
                    already_uploaded=external_id in existing,
                    product_id=existing.get(external_id),
                )
                for external_id, title, image_url, price, row_currency, orders, rating in found
            ],
            page=page,
            page_size=CATEGORY_IMPORT_PAGE_SIZE,
            has_next=has_next,
            source=source,
        )

    async def _search_category(
        self, *, category_id: int, page: int, country: str, currency: str
    ) -> tuple[list[tuple[str, Any, Any, Any, Any, Any, Any]], bool]:
        """One page of 25, assembled from AliExpress's own pages.

        Measured live on 2026-12-18: the search returns at most
        ``_SEARCH_PAGE_MAX`` (20) products whatever ``pageSize`` asks for, and
        ``pageIndex`` counts its own pages. Asking for 25 therefore showed 20,
        and the next page started at the 21st, so nothing was lost but the
        owner's "25 at a time" was not met. The page is now cut from the
        AliExpress pages that cover it (one or two requests).
        """
        size = CATEGORY_IMPORT_PAGE_SIZE
        first = (page - 1) * size
        ae_page = first // _SEARCH_PAGE_MAX + 1
        skip = first - (ae_page - 1) * _SEARCH_PAGE_MAX
        keyword: str | None = None
        found: list[SearchProduct] = []
        seen: set[str] = set()
        total: int | None = None
        exhausted = False
        while len(found) < size:
            result, keyword = await self._search_page(
                category_id=category_id,
                ae_page=ae_page,
                keyword=keyword,
                country=country,
                currency=currency,
            )
            total = result.total_count
            # AliExpress's pages shift between requests (the count moved
            # between 5,286 and 5,291 live), so the last product of one page
            # can come back first on the next. Once is enough: a page with the
            # same product twice could not be started (one row per product
            # per batch), production 2026-12-18.
            for listed in result.products[skip:]:
                if listed.external_id not in seen:
                    seen.add(listed.external_id)
                    found.append(listed)
            skip = 0
            # A short page is not the end: live, a full category answered 19
            # on its page 4 of 5,286 (2026-12-18), and stopping there cut the
            # owner's page to 4 products. The count says where the end is;
            # the length only when there is no count, or nothing came back.
            if not result.products:
                exhausted = True
                break
            if total is not None:
                if ae_page * _SEARCH_PAGE_MAX >= total:
                    exhausted = True
                    break
            elif len(result.products) < _SEARCH_PAGE_MAX:
                exhausted = True
                break
            ae_page += 1
        found = found[:size]
        has_next = total > page * size if total is not None else not exhausted
        return (
            [
                (p.external_id, p.title, p.image_url, p.price, p.currency, p.orders, p.rating)
                for p in found
            ],
            has_next,
        )

    async def _search_page(
        self,
        *,
        category_id: int,
        ae_page: int,
        keyword: str | None,
        country: str,
        currency: str,
    ) -> tuple[SearchPage, str | None]:
        """One AliExpress search page, and the keyword it needed (if any).

        Measured live on 2026-12-18: a top-level category alone (Pet Products,
        100006664) is refused with ``RECOMMEND_ERROR``; the same category
        with its own name as ``keyWord`` answers 5,286 products. So a
        ``RECOMMEND_ERROR`` is retried once with the category's name, and
        the keyword is then kept for the following pages.
        """
        params = {
            "categoryId": str(category_id),
            "sortBy": _SEARCH_SORT,
            "pageIndex": str(ae_page),
            "pageSize": str(_SEARCH_PAGE_MAX),
            "countryCode": country,
            "currency": currency,
            "local": "en_US",
        }
        if keyword is not None:
            params["keyWord"] = keyword
        payload = await self._search_call(category_id, params)
        if text_search_refused(payload):
            code, _message = text_search_status(payload)
            if code == _NEEDS_KEYWORD and keyword is None:
                name = await self._category_name(category_id)
                if name:
                    payload = await self._search_call(category_id, {**params, "keyWord": name})
                    keyword = name
                    if not text_search_refused(payload):
                        return parse_text_search(payload), keyword
                    code, _message = text_search_status(payload)
            self.logger.warning(
                "aliexpress_category_search_unavailable",
                category_id=category_id,
                upstream_code=code,
                error="refused_in_body",
            )
            raise AliExpressCategorySearchUnavailableError(upstream_code=code)
        return parse_text_search(payload), keyword

    async def _search_call(self, category_id: int, params: dict[str, str]) -> dict[str, Any]:
        try:
            return await self._call(_SEARCH_METHOD, params)
        except _ACCESS_ERRORS:
            raise
        except AliExpressError as exc:
            if exc.retryable:
                raise
            self.logger.warning(
                "aliexpress_category_search_unavailable",
                category_id=category_id,
                upstream_code=exc.upstream_code,
                error=exc.code,
            )
            raise AliExpressCategorySearchUnavailableError(upstream_code=exc.upstream_code) from exc

    async def _category_name(self, category_id: int) -> str | None:
        for category in await self.categories():
            if category.category_id == category_id:
                return category.category_name
        return None

    # -- Starting and reading a batch ---------------------------------------

    async def start(
        self,
        *,
        store_id: uuid.UUID,
        choices: list[CategoryImportChoice],
        requested_by_user_id: uuid.UUID | None,
    ) -> tuple[uuid.UUID, list[CategoryImportItem]]:
        """Record the chosen products. The caller queues the task after commit.

        A product the workspace already has is recorded as ``skipped`` and
        never worked on. The page does not offer those, but the page is not
        the control: this is.
        """
        store = await self.woocommerce_store(store_id)
        if store.status is not StoreStatus.CONNECTED:
            raise ValidationError(
                "This WooCommerce store is not connected. Reconnect it in "
                "Settings > Integrations, then try again."
            )
        existing = await self.products.existing_external_ids(
            source=ProductSource.ALIEXPRESS,
            external_ids=[choice.external_id for choice in choices],
        )
        batch_id = uuid.uuid4()
        rows: list[CategoryImportItem] = []
        for position, choice in enumerate(choices):
            present = existing.get(choice.external_id)
            rows.append(
                await self.items.create(
                    batch_id=batch_id,
                    store_id=store.id,
                    requested_by_user_id=requested_by_user_id,
                    external_id=choice.external_id,
                    position=position,
                    title=choice.title,
                    image_url=choice.image_url,
                    state=(
                        CategoryImportItemState.SKIPPED.value
                        if present is not None
                        else CategoryImportItemState.QUEUED.value
                    ),
                    product_id=present,
                )
            )
        self.logger.info(
            "category_import_started",
            batch_id=str(batch_id),
            store_id=str(store.id),
            chosen=len(rows),
            skipped=len(existing),
        )
        return batch_id, rows

    async def batch(self, batch_id: uuid.UUID) -> list[CategoryImportItem]:
        rows = await self.items.list_for_batch(batch_id)
        if not rows:
            raise NotFoundError("Import batch not found.")
        return rows

    # -- The task's steps, one transaction each -----------------------------

    async def queued_item_ids(self, batch_id: uuid.UUID) -> list[uuid.UUID]:
        return await self.items.queued_ids(batch_id)

    async def begin_item(self, item_id: uuid.UUID) -> BatchItemWork | None:
        """Take the row for this delivery, or ``None`` when another delivery
        of the same batch got there first (or the row is gone)."""
        if not await self.items.claim(item_id):
            return None
        row = await self.items.get_by_id(item_id)
        if row is None:
            return None
        return BatchItemWork(
            item_id=row.id,
            external_id=row.external_id,
            store_id=row.store_id,
            requested_by_user_id=row.requested_by_user_id,
        )

    async def import_item(self, work: BatchItemWork) -> uuid.UUID:
        """Import the product as a DropPilot draft and note it on the row.

        Committed on its own, before the store is contacted, so a product the
        store then refuses still exists as a draft the merchant can open.
        """
        product = await ProductImportService(self.session).import_product(
            external_id=work.external_id,
            requested_by_user_id=work.requested_by_user_id,
            store_id=work.store_id,
        )
        await self.items.set_state(
            work.item_id, CategoryImportItemState.PROCESSING, product_id=product.id
        )
        return product.id

    async def upload_item(self, work: BatchItemWork, product_id: uuid.UUID) -> None:
        """Create the WooCommerce draft. Idempotent in the publisher: a rerun
        finds the listing (or the SKU in the store) and updates that product."""
        result = await WooCommercePublishService(self.session).publish(
            product_id=product_id,
            store_id=work.store_id,
            expected_updated_at=None,
            as_draft=True,
        )
        await self.items.set_state(
            work.item_id,
            CategoryImportItemState.UPLOADED,
            product_id=product_id,
            store_product_id=result.external_id,
            admin_url=result.admin_url,
            error_code=None,
            error_message=None,
        )

    async def requeue_item(self, work: BatchItemWork) -> None:
        """Put a row the task could not start on back to ``queued``.

        For a refusal that is about the moment, not the product (the supplier
        quota is spent). ``only_if_open`` for the same reason as a failure: a
        second delivery that has already finished the product keeps its
        result.
        """
        await self.items.set_state(
            work.item_id,
            CategoryImportItemState.QUEUED,
            only_if_open=True,
            started_at=None,
            finished_at=None,
        )

    async def record_failure(
        self,
        work: BatchItemWork,
        exc: Exception,
        *,
        product_id: uuid.UUID | None,
    ) -> None:
        """``needs_attention`` when a draft exists, ``failed`` when not."""
        code, message = _failure(exc)
        state = (
            CategoryImportItemState.NEEDS_ATTENTION
            if product_id is not None
            else CategoryImportItemState.FAILED
        )
        values: dict[str, Any] = {"error_code": code, "error_message": message}
        if product_id is not None:
            values["product_id"] = product_id
        await self.items.set_state(work.item_id, state, only_if_open=True, **values)
        self.logger.info(
            "category_import_item_not_uploaded",
            item_id=str(work.item_id),
            external_id=work.external_id,
            state=state.value,
            error=code,
            error_type=type(exc).__name__,
        )

    # -- Interrupted work ----------------------------------------------------

    async def interrupt_item(self, item_id: uuid.UUID, *, timed_out: bool) -> str | None:
        """Close a row whose work was cut short; returns the state it got,
        or ``None`` when it was not ``processing`` any more.

        A draft on the row means the upload may have started, so the store
        may have the product: ``needs_attention``, never an automatic second
        attempt. No draft means the import did not commit and the store was
        never contacted: ``failed``.
        """
        code, message = UPLOAD_INTERRUPTED
        if await self.items.transition(
            item_id=item_id,
            from_state=CategoryImportItemState.PROCESSING,
            to_state=CategoryImportItemState.NEEDS_ATTENTION,
            has_draft=True,
            error_code=code,
            error_message=message,
            finished_at=datetime.now(UTC),
        ):
            return CategoryImportItemState.NEEDS_ATTENTION.value
        code, message = IMPORT_TIMED_OUT if timed_out else IMPORT_INTERRUPTED
        if await self.items.transition(
            item_id=item_id,
            from_state=CategoryImportItemState.PROCESSING,
            to_state=CategoryImportItemState.FAILED,
            has_draft=False,
            error_code=code,
            error_message=message,
            finished_at=datetime.now(UTC),
        ):
            return CategoryImportItemState.FAILED.value
        return None

    async def recover_stalled(
        self, *, quiet_seconds: int, resume_seconds: int, limit: int
    ) -> StalledRecovery:
        """Settle this workspace's batches that have unfinished rows and
        that no task has touched for ``quiet_seconds``.

        ``quiet_seconds`` must be longer than the task's hard time limit.
        Then a quiet batch has no task alive, and any request it had open to
        the store has long ended, so what is decided here is not racing a
        write still in flight.

        Per row:

        * ``processing`` with a draft: the upload may have reached the
          store. ``needs_attention`` with the reason. This is the one case
          where the store's state is unknown, and it is not guessed at.
        * ``processing`` without a draft, or ``queued``: nothing was sent to
          the store, so it is safe to do again. Back to ``queued`` and the
          batch is sent to the queue, while the row is younger than
          ``resume_seconds``.
        * the same, older: ``failed`` with the reason. A merchant should not
          find products appearing in the store days after asking for them,
          and a batch that keeps dying must stop being resumed at some point.
        """
        now = datetime.now(UTC)
        requeue: list[uuid.UUID] = []
        resumed = attention = failed = 0
        for batch_id in await self.items.stalled_batch_ids(
            quiet_seconds=quiet_seconds, limit=limit
        ):
            code, message = UPLOAD_INTERRUPTED
            attention += await self.items.transition(
                batch_id=batch_id,
                from_state=CategoryImportItemState.PROCESSING,
                to_state=CategoryImportItemState.NEEDS_ATTENTION,
                has_draft=True,
                quiet_seconds=quiet_seconds,
                error_code=code,
                error_message=message,
                finished_at=now,
            )
            resumed += await self.items.transition(
                batch_id=batch_id,
                from_state=CategoryImportItemState.PROCESSING,
                to_state=CategoryImportItemState.QUEUED,
                has_draft=False,
                quiet_seconds=quiet_seconds,
                created_within_seconds=resume_seconds,
                started_at=None,
            )
            code, message = IMPORT_INTERRUPTED
            for state, has_draft in (
                # Said again here so that a processing row with a draft can
                # never be failed, whatever order these statements run in.
                (CategoryImportItemState.PROCESSING, False),
                (CategoryImportItemState.QUEUED, None),
            ):
                failed += await self.items.transition(
                    batch_id=batch_id,
                    from_state=state,
                    to_state=CategoryImportItemState.FAILED,
                    has_draft=has_draft,
                    quiet_seconds=quiet_seconds,
                    created_before_seconds=resume_seconds,
                    error_code=code,
                    error_message=message,
                    finished_at=now,
                )
            if await self.items.touch_queued(batch_id):
                requeue.append(batch_id)
        if requeue or attention or failed or resumed:
            self.logger.info(
                "category_import_stalled_recovered",
                requeued_batches=len(requeue),
                resumed=resumed,
                needs_attention=attention,
                failed=failed,
            )
        return StalledRecovery(
            requeue=requeue, resumed=resumed, needs_attention=attention, failed=failed
        )


__all__ = [
    "IMPORT_INTERRUPTED",
    "IMPORT_TIMED_OUT",
    "UPLOAD_INTERRUPTED",
    "BatchItemWork",
    "CategoryImportService",
    "ListedPage",
    "ListedProduct",
    "StalledRecovery",
]
