"""Category batch import: the search parser, the request rules, the
repository's tenant scoping and the task's registration.

Runs without a database or the network. **The search fixture is hand-written
from AliExpress's published description of the method, not captured**: these
tests pin how the parser behaves on that shape and on broken shapes. They are
not evidence that AliExpress sends that shape.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.core.context import MissingTenantContextError, clear_context, set_tenant_id
from app.core.exceptions import ValidationError
from app.integrations.aliexpress.catalog import (
    parse_text_search,
    text_search_refused,
    text_search_status,
)
from app.models.category_import import CategoryImportItem
from app.models.product import ProductSource
from app.repositories.category_import import CategoryImportItemRepository
from app.repositories.product import ProductRepository
from app.schemas.category_import import CategoryImportStartRequest
from app.services.category_import import _failure
from app.tasks import category_import as tasks
from app.workers.base import QUOTA_WAIT_MAX_RETRIES
from app.workers.celery_app import celery_app

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "aliexpress"
DOCUMENTED = json.loads((FIXTURE / "text_search_documented.json").read_text(encoding="utf-8"))


def _sql(statement: Any) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


class TestSearchParser:
    def test_the_documented_shape_yields_products(self) -> None:
        page = parse_text_search(DOCUMENTED)

        assert page.total_count == 61
        first = page.products[0]
        assert first.external_id == "1005006000000001"
        assert first.title == "Stainless steel insulated bottle 500ml"
        # The price in the requested currency, not the seller's own.
        assert first.price == Decimal("7.75")
        assert first.currency == "GBP"
        assert first.rating == Decimal("4.8")

    def test_a_protocol_relative_image_becomes_https(self) -> None:
        first, second, *_ = parse_text_search(DOCUMENTED).products
        assert first.image_url == (
            "https://ae01.alicdn.com/kf/S0000000000000000000000000000001a.jpg"
        )
        assert second.image_url is not None and second.image_url.startswith("https://")

    def test_an_order_count_is_read_from_a_number_or_display_text(self) -> None:
        first, second, *_ = parse_text_search(DOCUMENTED).products
        assert first.orders == 1000
        assert second.orders == 37

    def test_an_integer_id_and_an_id_only_in_the_address_are_both_recovered(self) -> None:
        ids = [p.external_id for p in parse_text_search(DOCUMENTED).products]
        assert ids == ["1005006000000001", "1005006000000002", "1005006000000003"]

    def test_an_entry_without_an_id_and_a_repeated_id_are_dropped(self) -> None:
        assert len(parse_text_search(DOCUMENTED).products) == 3

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"aliexpress_ds_text_search_response": None},
            {"aliexpress_ds_text_search_response": {"data": None}},
            {"aliexpress_ds_text_search_response": {"data": {"products": "nope"}}},
            {"aliexpress_ds_text_search_response": {"data": {"products": {"x": []}}}},
            {"aliexpress_ds_text_search_response": {"data": {"products": [None, 3, "a"]}}},
        ],
    )
    def test_an_unexpected_shape_is_an_empty_page_not_an_error(
        self, payload: dict[str, Any]
    ) -> None:
        page = parse_text_search(payload)
        assert page.products == []
        assert page.total_count is None

    def test_a_bare_list_and_snake_case_names_are_read_too(self) -> None:
        page = parse_text_search(
            {"result": {"products": [{"product_id": 123456789, "subject": "Plain"}]}}
        )
        assert [(p.external_id, p.title) for p in page.products] == [("123456789", "Plain")]

    def test_an_image_that_is_not_https_is_not_passed_on(self) -> None:
        page = parse_text_search(
            {"data": {"products": [{"itemId": "123456789", "itemMainPic": "http://x/y.jpg"}]}}
        )
        assert page.products[0].image_url is None

    def test_a_non_numeric_price_is_left_empty(self) -> None:
        page = parse_text_search(
            {"data": {"products": [{"itemId": "123456789", "targetSalePrice": "NaN"}]}}
        )
        assert page.products[0].price is None


class TestSearchRefusal:
    @pytest.mark.parametrize("code", ["00", "0", "200", 200])
    def test_a_success_code_is_not_a_refusal(self, code: Any) -> None:
        assert text_search_refused({"aliexpress_ds_text_search_response": {"code": code}}) is False

    def test_an_answer_without_a_code_is_not_a_refusal(self) -> None:
        assert text_search_refused({"aliexpress_ds_text_search_response": {"data": {}}}) is False

    def test_the_refusal_seen_in_phase_4_is_one(self) -> None:
        payload = {
            "aliexpress_ds_text_search_response": {
                "rsp_code": "NGSELECTION_SEARCH_ERROR",
                "rsp_msg": "search error",
            }
        }
        assert text_search_refused(payload) is True
        assert text_search_status(payload) == ("NGSELECTION_SEARCH_ERROR", "search error")


class TestStartRequest:
    def _body(self, count: int) -> dict[str, Any]:
        return {
            "storeId": str(uuid.uuid4()),
            "items": [{"externalId": str(1005006000000000 + n)} for n in range(count)],
        }

    def test_twenty_five_products_are_accepted(self) -> None:
        assert len(CategoryImportStartRequest.model_validate(self._body(25)).items) == 25

    def test_a_twenty_sixth_is_refused(self) -> None:
        with pytest.raises(PydanticValidationError):
            CategoryImportStartRequest.model_validate(self._body(26))

    def test_an_empty_choice_is_refused(self) -> None:
        with pytest.raises(PydanticValidationError):
            CategoryImportStartRequest.model_validate(self._body(0))

    def test_the_same_product_twice_is_refused(self) -> None:
        body = self._body(1)
        body["items"].append(
            {"externalId": "https://www.aliexpress.com/item/1005006000000000.html"}
        )
        with pytest.raises(PydanticValidationError):
            CategoryImportStartRequest.model_validate(body)

    def test_something_that_is_not_a_product_id_is_refused(self) -> None:
        body = self._body(1)
        body["items"][0]["externalId"] = "'; DROP TABLE products; --"
        with pytest.raises(PydanticValidationError):
            CategoryImportStartRequest.model_validate(body)

    def test_an_image_address_that_is_not_https_is_dropped(self) -> None:
        body = self._body(1)
        body["items"][0]["imageUrl"] = "javascript:alert(1)"
        assert CategoryImportStartRequest.model_validate(body).items[0].image_url is None


class TestTenantScoping:
    def test_a_batch_is_read_for_the_bound_tenant_only(self, tenant_id: uuid.UUID) -> None:
        set_tenant_id(tenant_id)
        session = MagicMock()
        sql = _sql(CategoryImportItemRepository(session)._base_query())
        assert "category_import_items.tenant_id" in sql
        assert str(tenant_id) in sql
        assert "category_import_items.deleted_at IS NULL" in sql

    def test_nothing_is_read_without_a_tenant(self) -> None:
        clear_context()
        with pytest.raises(MissingTenantContextError):
            CategoryImportItemRepository(MagicMock())._base_query()

    async def test_a_state_change_names_the_tenant(self, tenant_id: uuid.UUID) -> None:
        """``set_state`` is a bulk UPDATE, which ``_base_query`` does not
        cover, so its tenant predicate is checked on its own."""
        from unittest.mock import AsyncMock

        from app.models.category_import import CategoryImportItemState

        set_tenant_id(tenant_id)
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=1))
        changed = await CategoryImportItemRepository(session).set_state(
            uuid.uuid4(), CategoryImportItemState.FAILED, only_if_open=True
        )
        sql = _sql(session.execute.await_args.args[0])
        assert changed is True
        assert f"category_import_items.tenant_id = '{tenant_id}'" in sql
        assert "category_import_items.state IN ('queued', 'processing')" in sql

    async def test_a_state_change_without_a_tenant_is_refused(self) -> None:
        from app.models.category_import import CategoryImportItemState

        clear_context()
        with pytest.raises(MissingTenantContextError):
            await CategoryImportItemRepository(MagicMock()).set_state(
                uuid.uuid4(), CategoryImportItemState.FAILED
            )

    async def test_already_uploaded_is_looked_up_for_the_bound_tenant_only(
        self, tenant_id: uuid.UUID
    ) -> None:
        from unittest.mock import AsyncMock

        set_tenant_id(tenant_id)
        session = MagicMock()
        session.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: []))
        await ProductRepository(session).existing_external_ids(
            source=ProductSource.ALIEXPRESS, external_ids=["1", "2"]
        )
        sql = _sql(session.execute.await_args.args[0])
        assert f"products.tenant_id = '{tenant_id}'" in sql
        assert "products.external_id IN ('1', '2')" in sql
        assert "products.deleted_at IS NULL" in sql

    def test_the_table_is_tenant_owned(self) -> None:
        assert "tenant_id" in CategoryImportItem.__table__.c


class TestFailureText:
    def test_a_publish_block_reports_the_first_blocker(self) -> None:
        exc = ValidationError(
            "Set a selling price on the Pricing tab for this store.",
            details={
                "reason": "publish_blocked",
                "blocker_codes": "price_missing,quantity_missing",
            },
        )
        assert _failure(exc) == (
            "price_missing",
            "Set a selling price on the Pricing tab for this store.",
        )

    def test_an_unexpected_error_never_shows_its_own_text(self) -> None:
        code, message = _failure(RuntimeError("password=hunter2 at 10.0.0.5"))
        assert code == "unexpected_error"
        assert "hunter2" not in message


class TestTask:
    def test_the_task_is_registered_and_imported_by_the_worker(self) -> None:
        assert tasks.run_category_import.name == "category_import.run"
        assert "app.tasks.category_import" in celery_app.conf.imports

    @pytest.mark.parametrize(
        ("retries", "may_wait"),
        [(0, True), (QUOTA_WAIT_MAX_RETRIES - 1, True), (QUOTA_WAIT_MAX_RETRIES, False)],
    )
    def test_a_spent_quota_is_waited_for_only_while_the_task_has_waits_left(
        self, monkeypatch: pytest.MonkeyPatch, retries: int, may_wait: bool
    ) -> None:
        """On its last run the task must record the refusal on the row: a
        raise nobody retries would leave the batch ``queued`` for good."""
        seen: dict[str, Any] = {}

        async def batch(_tenant: uuid.UUID, _batch: uuid.UUID, *, may_wait: bool) -> dict[str, Any]:
            seen["may_wait"] = may_wait
            return {}

        monkeypatch.setattr(tasks, "_process_batch", batch)
        task = tasks.run_category_import
        task.push_request(retries=retries)
        try:
            task.run(str(uuid.uuid4()), str(uuid.uuid4()))
        finally:
            task.pop_request()

        assert seen == {"may_wait": may_wait}

    def test_the_task_is_queued_only_once_the_rows_are_committed(
        self, tenant_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_tenant_id(tenant_id)
        queued: list[tuple[str, str]] = []
        monkeypatch.setattr(tasks.run_category_import, "delay", lambda *args: queued.append(args))
        sync_session = Session()
        batch_id = uuid.uuid4()

        tasks.queue_after_commit(SimpleNamespace(sync_session=sync_session), batch_id)
        assert queued == []

        sync_session.commit()
        assert queued == [(str(tenant_id), str(batch_id))]

    def test_a_rollback_queues_nothing(
        self, tenant_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_tenant_id(tenant_id)
        queued: list[Any] = []
        monkeypatch.setattr(tasks.run_category_import, "delay", lambda *args: queued.append(args))
        sync_session = Session()
        tasks.queue_after_commit(SimpleNamespace(sync_session=sync_session), uuid.uuid4())
        sync_session.rollback()
        assert queued == []

    def test_a_broker_outage_does_not_escape_the_commit(
        self, tenant_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        set_tenant_id(tenant_id)

        def down(*_args: Any) -> None:
            raise ConnectionError("broker unreachable")

        monkeypatch.setattr(tasks.run_category_import, "delay", down)
        sync_session = Session()
        tasks.queue_after_commit(SimpleNamespace(sync_session=sync_session), uuid.uuid4())
        sync_session.commit()
