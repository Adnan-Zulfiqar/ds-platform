"""Images bound for WooCommerce come from the AliExpress host WordPress can
reliably download (see ``fetchable_image_url``)."""

from __future__ import annotations

import pytest

from app.integrations.woocommerce.publish import fetchable_image_url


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
