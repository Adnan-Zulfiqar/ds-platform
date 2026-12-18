"""Images bound for WooCommerce come from the AliExpress host WordPress can
reliably download (see ``fetchable_image_url``)."""

from __future__ import annotations

import pytest

from app.integrations.woocommerce.client import TIMEOUT, WRITE_TIMEOUT
from app.integrations.woocommerce.publish import _next_chunk, fetchable_image_url


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        (
            "https://ae01.alicdn.com/kf/Sdb83461b3a264aeda45563e7734b3a9ak.png",
            "https://ae-pic-a1.aliexpress-media.com/kf/Sdb83461b3a264aeda45563e7734b3a9ak.png",
        ),
        (
            "https://ae04.alicdn.com/kf/Habc.jpg_640x640.jpg?x=1",
            "https://ae-pic-a1.aliexpress-media.com/kf/Habc.jpg_640x640.jpg?x=1",
        ),
    ],
)
def test_an_aliexpress_cdn_image_is_sent_from_the_reliable_host(given: str, sent: str) -> None:
    assert fetchable_image_url(given) == sent


@pytest.mark.parametrize(
    "url",
    [
        "https://img.alicdn.com/kf/Habc.jpg",  # not an aeNN host
        "https://ae01.alicdn.com/other/Habc.jpg",  # not a /kf/ path
        "http://ae01.alicdn.com/kf/Habc.jpg",  # not https
        "https://cdn.example.com/kf/Habc.jpg",
        "https://evil.ae01.alicdn.com.example.com/kf/Habc.jpg",
    ],
)
def test_any_other_image_url_is_sent_unchanged(url: str) -> None:
    assert fetchable_image_url(url) == url


def _create(n: int, src: str | None) -> tuple[str, dict[str, object]]:
    item: dict[str, object] = {"sku": f"dpv-{n}"}
    if src is not None:
        item["image"] = {"src": src}
    return ("create", item)


def test_a_new_image_goes_in_one_request_only_and_waits_for_its_media_id() -> None:
    pending = [_create(1, "a"), _create(2, "a"), _create(3, "b"), _create(4, None)]

    chunk, later = _next_chunk(pending, {})

    assert [item["sku"] for _, item in chunk] == ["dpv-1", "dpv-3", "dpv-4"]
    assert [item["sku"] for _, item in later] == ["dpv-2"]


def test_an_image_the_store_already_has_is_sent_by_media_id() -> None:
    chunk, later = _next_chunk([_create(1, "a"), _create(2, "a")], {"a": 77})

    assert [item["image"] for _, item in chunk] == [{"id": 77}, {"id": 77}]
    assert later == []


def test_a_request_holds_at_most_twenty_variations_and_always_makes_progress() -> None:
    pending = [_create(n, f"img-{n}") for n in range(45)]
    sizes = []
    while pending:
        chunk, pending = _next_chunk(pending, {})
        assert chunk, "every call sends something"
        sizes.append(len(chunk))
    assert sizes == [20, 20, 5]


def test_store_writes_wait_longer_than_reads() -> None:
    """WordPress downloads images inside a write before answering."""
    assert WRITE_TIMEOUT.read is not None and TIMEOUT.read is not None
    assert WRITE_TIMEOUT.read >= 120 > TIMEOUT.read
