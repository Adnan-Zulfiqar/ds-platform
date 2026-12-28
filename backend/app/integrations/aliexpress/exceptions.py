"""AliExpress integration errors.

All inherit from :class:`ExternalServiceError`, which Phase 0 defined for
exactly this purpose. The global handler therefore already knows how to render
them, and none of the HTTP layer needed changing to accommodate this phase.

The distinction that matters throughout: **which failures are worth retrying.**
A timeout is; a rejected app secret is not, and retrying it three times only
delays telling the user something they must fix. Every exception here declares
``retryable`` so callers do not have to guess from a status code.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import ExternalServiceError

SERVICE_NAME = "aliexpress"


class AliExpressError(ExternalServiceError):
    """Base for every AliExpress failure."""

    code = "aliexpress_error"
    message = "The AliExpress integration encountered an error."

    #: Whether retrying the identical request could plausibly succeed.
    retryable: bool = False

    def __init__(
        self,
        message: str | None = None,
        *,
        upstream_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged: dict[str, Any] = {**(details or {})}
        if upstream_code:
            merged["upstream_code"] = upstream_code
        super().__init__(message, service=SERVICE_NAME, details=merged)
        self.upstream_code = upstream_code


class AliExpressTimeoutError(AliExpressError):
    """The request exceeded its timeout.

    Retryable: the call may simply have been slow, and the operation may not
    have been processed at all.
    """

    code = "aliexpress_timeout"
    message = "AliExpress did not respond in time."
    retryable = True


class AliExpressUnavailableError(AliExpressError):
    """A 5xx, or the connection could not be established."""

    code = "aliexpress_unavailable"
    message = "AliExpress is temporarily unavailable."
    retryable = True


class AliExpressRateLimitError(AliExpressError):
    """Quota exhausted, ours or theirs.

    Retryable, but only after waiting. ``retry_after_seconds`` carries the delay
    when the response or our own limiter supplies one; retrying immediately
    would deepen the problem.

    ``retry_after_is_estimate`` is true when AliExpress refused without saying
    for how long and the delay is this platform's assumption. Whoever waits
    must then lengthen the wait on each further refusal, because the limit
    may be one that does not reopen for hours.
    """

    code = "aliexpress_rate_limited"
    message = "The AliExpress request quota has been exhausted. Please retry later."
    retryable = True

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after_seconds: int | None = None,
        retry_after_is_estimate: bool = False,
        upstream_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, upstream_code=upstream_code, details=details)
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_is_estimate = retry_after_is_estimate


class AliExpressAuthError(AliExpressError):
    """Credentials were rejected.

    **Not retryable.** A wrong app secret is wrong every time; retrying wastes
    quota and delays telling the user what they need to fix.
    """

    code = "aliexpress_auth_failed"
    message = "AliExpress rejected the credentials for this connection."
    status_code = 400


class AliExpressTokenExpiredError(AliExpressAuthError):
    """The access token has expired and needs refreshing.

    Separate from a general auth failure because the response differs: this one
    is recoverable without the user doing anything, by exchanging the refresh
    token.
    """

    code = "aliexpress_token_expired"
    message = "The AliExpress access token has expired."


class AliExpressReconnectRequiredError(AliExpressAuthError):
    """The saved authorization is dead; only the merchant reconnecting fixes it.

    Raised when AliExpress rejects the refresh token (live: ``IllegalRefreshToken``
    on ``/auth/token/refresh``) and, from then on, **without a network call**
    for as long as the connection stays marked as needing a reconnect. The
    owner's stack showed why the second half matters: every scheduled product
    refresh repeated the same doomed refresh call, one per product.

    Callers that sweep many products treat this as "stop this tenant's
    AliExpress work for this run", not as a per-product failure.
    """

    code = "aliexpress_reconnect_required"
    message = (
        "AliExpress no longer accepts the saved authorization. Reconnect "
        "AliExpress in Settings > Integrations to resume supplier sync, orders "
        "and tracking."
    )
    status_code = 409


class AliExpressNotConnectedError(AliExpressError):
    """No usable merchant connection exists for this tenant.

    Used for seller-account operations (orders, tracking). Product import uses
    :class:`AliExpressCatalogNotConfiguredError` when the platform catalog
    token is also missing.
    """

    code = "aliexpress_not_connected"
    message = "No AliExpress account is connected for this workspace."
    status_code = 409


class AliExpressCatalogNotConfiguredError(AliExpressError):
    """Product fetch cannot run: no platform catalog token and no merchant OAuth.

    Import no longer requires every merchant to connect AliExpress. The Open
    Platform still requires *an* access token for ``ds.product.get``; that
    token is normally the platform catalog credential
    (``ALIEXPRESS_CATALOG_ACCESS_TOKEN``).
    """

    code = "aliexpress_catalog_not_configured"
    message = (
        "Product import is not configured on this server. Set "
        "ALIEXPRESS_CATALOG_ACCESS_TOKEN (platform dropshipper token), or "
        "connect AliExpress only if you need orders and tracking."
    )
    status_code = 503


class AliExpressResponseError(AliExpressError):
    """A well-formed HTTP response the client could not interpret.

    Covers malformed JSON and a documented error payload with an unrecognised
    code. Not retryable: the same request produces the same unusable answer.
    """

    code = "aliexpress_invalid_response"
    message = "AliExpress returned an unexpected response."


class AliExpressCategorySearchUnavailableError(AliExpressError):
    """AliExpress would not list a category's products.

    Its own code so the category import page can offer a supplier feed
    instead. ``aliexpress.ds.text.search`` has refused this account before
    (``NGSELECTION_SEARCH_ERROR``), and no successful answer has ever been
    captured, so a refusal here is an expected outcome, not an incident.
    """

    code = "aliexpress_category_search_unavailable"
    message = (
        "AliExpress did not list the products of this category. Try another "
        "category, or choose a supplier feed instead."
    )


class AliExpressProductUnavailableError(AliExpressError):
    """The listing is missing, removed, or not visible to this account.

    Distinct from a generic platform 404 so the UI can offer reconnect /
    open-on-AliExpress actions instead of implying our product row is gone.
    """

    code = "aliexpress_product_unavailable"
    message = (
        "This AliExpress listing is unavailable, removed, restricted, or not "
        "accessible through the catalogue credentials for this deployment."
    )
    status_code = 404


class AliExpressShipToProhibitedError(AliExpressError):
    """AliExpress refused product detail for the requested ship-to country.

    Live observation (2026-08): rsp_code 482 / SHIP_TO_COUNTRY_PROHIBITED
    returns an empty product envelope. Mapping that to a generic "not found"
    hid the real fix (retry with another ship-to country).
    """

    code = "aliexpress_ship_to_prohibited"
    message = (
        "This listing cannot be imported for the selected ship-to country. "
        "Try another destination country, or open the listing on AliExpress "
        "to confirm where it ships."
    )
    status_code = 422


class AliExpressOAuthStateError(AliExpressError):
    """The OAuth ``state`` parameter was missing, unknown, or expired.

    Treated as a security event rather than a validation slip. A callback with
    no matching state is either a stale browser tab or a forged request trying
    to bind an attacker's supplier account to someone else's workspace.
    """

    code = "aliexpress_invalid_state"
    message = "This authorization request is no longer valid. Please start again."
    status_code = 400


__all__ = [
    "SERVICE_NAME",
    "AliExpressAuthError",
    "AliExpressCatalogNotConfiguredError",
    "AliExpressCategorySearchUnavailableError",
    "AliExpressError",
    "AliExpressNotConnectedError",
    "AliExpressOAuthStateError",
    "AliExpressProductUnavailableError",
    "AliExpressRateLimitError",
    "AliExpressReconnectRequiredError",
    "AliExpressResponseError",
    "AliExpressShipToProhibitedError",
    "AliExpressTimeoutError",
    "AliExpressTokenExpiredError",
    "AliExpressUnavailableError",
]
