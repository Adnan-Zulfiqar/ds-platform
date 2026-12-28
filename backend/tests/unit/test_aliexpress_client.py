"""Tests for the AliExpress client and signing.

No network and no credentials. Responses are supplied through
``httpx.MockTransport``, which exercises the real client code — including
parsing, error mapping, and retries — against a controlled server.

The behaviour under test is the client's contract with the rest of the
application: every failure arrives as a typed exception, and only failures that
could plausibly resolve themselves are retried.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.integrations.aliexpress import client as client_module
from app.integrations.aliexpress.auth import (
    build_signed_params,
    resolve_token_expiry,
    sign_request,
    signing_path_for,
)
from app.integrations.aliexpress.client import AliExpressClient
from app.integrations.aliexpress.exceptions import (
    AliExpressAuthError,
    AliExpressError,
    AliExpressRateLimitError,
    AliExpressResponseError,
    AliExpressTimeoutError,
    AliExpressTokenExpiredError,
    AliExpressUnavailableError,
)
from app.integrations.rate_limiter import RateLimitDecision, compute_backoff

pytestmark = pytest.mark.unit

APP_KEY = "test-app-key"
APP_SECRET = "test-app-secret-never-real"
TENANT = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def _allow_all_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass the outbound rate limiter, which needs Redis.

    The limiter has its own tests; here it would only add a dependency and
    obscure what is being exercised.
    """

    async def _allow(self: Any, tenant_id: str) -> RateLimitDecision:
        return RateLimitDecision(allowed=True, remaining=99, retry_after_seconds=0)

    monkeypatch.setattr("app.integrations.rate_limiter.OutboundRateLimiter.acquire", _allow)


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove backoff sleeps so retry paths run instantly."""

    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(client_module.asyncio, "sleep", _instant)


def mock_client(handler: Any) -> Any:
    """Patch httpx.AsyncClient so the real client talks to a mock transport."""

    class _Patched(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(**kwargs)

    return _Patched


def build(access_token: str | None = "token") -> AliExpressClient:
    return AliExpressClient(
        app_key=APP_KEY, app_secret=APP_SECRET, tenant_id=TENANT, access_token=access_token
    )


class TestSigning:
    def test_signature_is_deterministic(self) -> None:
        params = {"method": "test", "app_key": APP_KEY, "timestamp": "1700000000000"}
        assert sign_request(params, app_secret=APP_SECRET) == sign_request(
            params, app_secret=APP_SECRET
        )

    def test_signature_changes_with_any_parameter(self) -> None:
        base = {"method": "test", "app_key": APP_KEY}
        assert sign_request(base, app_secret=APP_SECRET) != sign_request(
            {**base, "extra": "1"}, app_secret=APP_SECRET
        )

    def test_signature_changes_with_the_secret(self) -> None:
        """Otherwise the signature would authenticate nothing."""
        params = {"method": "test"}
        assert sign_request(params, app_secret="secret-a") != sign_request(
            params, app_secret="secret-b"
        )

    def test_parameter_order_does_not_matter(self) -> None:
        """Parameters are sorted before signing, so dict order is irrelevant."""
        assert sign_request({"b": "2", "a": "1"}, app_secret=APP_SECRET) == sign_request(
            {"a": "1", "b": "2"}, app_secret=APP_SECRET
        )

    def test_only_sign_itself_is_excluded(self) -> None:
        """`sign` cannot sign itself. Nothing else is exempt."""
        base = {"method": "test"}
        assert sign_request(base, app_secret=APP_SECRET) == sign_request(
            {**base, "sign": "ignored"}, app_secret=APP_SECRET
        )

    def test_sign_method_is_part_of_the_signature(self) -> None:
        """The regression from the first live token exchange.

        Excluding `sign_method` from the base string returned
        `IncompleteSignature` on every call. The gateway does verify it, so
        omitting it produces a signature the gateway cannot reproduce — and the
        error names neither the parameter nor the scheme, which is why this is
        pinned rather than left to be rediscovered.
        """
        base = {"method": "test"}
        assert sign_request(base, app_secret=APP_SECRET) != sign_request(
            {**base, "sign_method": "sha256"}, app_secret=APP_SECRET
        )

    def test_signature_is_upper_hex(self) -> None:
        signature = sign_request({"a": "1"}, app_secret=APP_SECRET)
        assert signature == signature.upper()
        assert all(c in "0123456789ABCDEF" for c in signature)

    def test_the_secret_never_appears_in_the_signed_parameters(self) -> None:
        """The secret is an HMAC key, never a transmitted value."""
        signed = build_signed_params({"method": "test"}, app_key=APP_KEY, app_secret=APP_SECRET)
        assert APP_SECRET not in str(signed)

    def test_envelope_adds_the_required_fields(self) -> None:
        signed = build_signed_params({"method": "test"}, app_key=APP_KEY, app_secret=APP_SECRET)
        assert signed["app_key"] == APP_KEY
        assert signed["sign_method"] == "sha256"
        assert signed["timestamp"].isdigit()
        assert signed["sign"]


class TestSigningPath:
    """The API path prefix rule.

    Phase 3.5 found that token exchange signed *without* the path prefix, which
    REST-style endpoints require. The gateway rejects that as an invalid
    signature with no indication of which half is wrong, so the rule is pinned
    here rather than left to be rediscovered.
    """

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            # REST style: path prefixed, minus the /rest routing segment.
            ("https://api-sg.aliexpress.com/rest/auth/token/create", "/auth/token/create"),
            ("https://api-sg.aliexpress.com/rest/auth/token/refresh", "/auth/token/refresh"),
            # TOP style: the method travels as a parameter, no path prefix.
            ("https://api-sg.aliexpress.com/sync", ""),
            # Trailing slashes must not change the result.
            ("https://api-sg.aliexpress.com/rest/auth/token/create/", "/auth/token/create"),
        ],
    )
    def test_derives_the_signing_path(self, url: str, expected: str) -> None:
        assert signing_path_for(url) == expected

    def test_the_path_changes_the_signature(self) -> None:
        """If it did not, the prefix would be decorative."""
        params = {"code": "abc", "grant_type": "authorization_code"}
        assert sign_request(params, app_secret=APP_SECRET) != sign_request(
            params, app_secret=APP_SECRET, api_path="/auth/token/create"
        )

    async def test_token_exchange_signs_with_the_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The regression test for the Phase 3.5 fix.

        Captures the signature the client actually sends and compares it with
        one computed independently using the path prefix.
        """
        captured: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            from urllib.parse import parse_qs

            body = parse_qs(request.content.decode())
            captured.update({k: v[0] for k, v in body.items()})
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        url = "https://api-sg.aliexpress.com/rest/auth/token/create"
        await build().exchange_token(url, {"code": "abc", "grant_type": "authorization_code"})

        # Recompute over exactly what was transmitted.
        sent = {k: v for k, v in captured.items() if k != "sign"}
        expected = sign_request(sent, app_secret=APP_SECRET, api_path="/auth/token/create")

        assert captured["sign"] == expected

        # And confirm it is *not* the unprefixed signature — the old behaviour.
        assert captured["sign"] != sign_request(sent, app_secret=APP_SECRET)


class TestTokenExpiryResolution:
    def test_expires_in_is_treated_as_a_duration(self) -> None:
        expiry = resolve_token_expiry(expires_in=3600, expire_time=None)
        assert expiry is not None

    def test_millisecond_timestamps_are_detected(self) -> None:
        """Treating milliseconds as seconds yields a date in 1970.

        A connection would then look permanently expired and refresh on every
        single request.
        """
        expiry = resolve_token_expiry(expires_in=None, expire_time=1_900_000_000_000)
        assert expiry is not None
        assert expiry.year > 2020

    def test_second_timestamps_still_work(self) -> None:
        expiry = resolve_token_expiry(expires_in=None, expire_time=1_900_000_000)
        assert expiry is not None
        assert expiry.year > 2020

    def test_missing_expiry_returns_none(self) -> None:
        """Callers must treat this as expired rather than as no expiry."""
        assert resolve_token_expiry(expires_in=None, expire_time=None) is None


class TestErrorMapping:
    async def test_expired_token_code_maps_to_token_expired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": "27", "msg": "Invalid access token"})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressTokenExpiredError):
            await build().call("aliexpress.test")

    async def test_signature_error_maps_to_auth_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": "25", "msg": "Invalid signature"})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressAuthError):
            await build().call("aliexpress.test")

    async def test_quota_code_maps_to_rate_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": "7", "msg": "App call limit"})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError):
            await build().call("aliexpress.test")

    async def test_an_error_inside_http_200_is_still_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AliExpress reports failure inside 200 as often as via a status code.

        Trusting the status alone would mean storing a token that does not
        exist.
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": "999", "msg": "Something failed"})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressResponseError):
            await build().call("aliexpress.test")

    async def test_a_wrapped_error_response_envelope_is_detected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: the gateway wraps errors in an `error_response` envelope.

        Found by Phase 5 live verification. The payload below is the **real
        captured response** to `aliexpress.ds.trade.order.get` with a missing
        parameter. Before the fix, validating only the top-level body meant
        `is_error` was false and the error body was returned as a success.
        """

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "error_response": {
                        "type": "ISV",
                        "code": "MissingParameter",
                        "msg": (
                            "The input parameter \u201corder_id\u201d that is mandatory "
                            "for processing this request is not supplied"
                        ),
                        "request_id": "213ba8d017855321073836012",
                    }
                },
            )

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressResponseError) as excinfo:
            await build().call("aliexpress.ds.trade.order.get")
        assert excinfo.value.upstream_code == "MissingParameter"

    async def test_a_wrapped_rate_limit_is_retried_not_returned(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: `ApiCallLimit` inside the envelope must trigger the retry.

        The real captured response — before the envelope fix this passed
        through as a success payload, silently skipping the retry that the
        rate-limit mapping exists to provide.
        """
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(
                    200,
                    json={
                        "error_response": {
                            "type": "ISV",
                            "code": "ApiCallLimit",
                            "msg": (
                                "Api access frequency exceeds the limit. "
                                "this ban will last 1 seconds"
                            ),
                            "request_id": "2140d6a517855321087302643",
                        }
                    },
                )
            return httpx.Response(200, json={"result": {"ok": True}})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        payload = await build().call("aliexpress.ds.commissionorder.listbyindex")

        assert attempts == 2
        assert payload == {"result": {"ok": True}}

    async def test_code_zero_is_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Some endpoints return code "0" to mean success."""

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": "0", "result": {"ok": True}})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        assert await build().call("aliexpress.test") == {
            "code": "0",
            "result": {"ok": True},
        }

    async def test_unparseable_body_maps_to_response_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>gateway error</html>")

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressResponseError):
            await build().call("aliexpress.test")

    async def test_timeout_maps_to_timeout_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("too slow")

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressTimeoutError):
            await build().call("aliexpress.test")

    async def test_missing_token_fails_before_any_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, json={})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressAuthError):
            await build(access_token=None).call("aliexpress.test")

        assert not called


class TestRetries:
    async def test_a_server_error_is_retried_then_raised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(503)

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressUnavailableError):
            await build().call("aliexpress.test")

        # One initial attempt plus the configured retries.
        assert attempts > 1

    async def test_a_transient_failure_that_recovers_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"result": "ok"})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        assert await build().call("aliexpress.test") == {"result": "ok"}
        assert attempts == 2

    async def test_an_auth_failure_is_not_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A wrong secret is wrong every time.

        Retrying wastes quota and delays telling the user what to fix.
        """
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(200, json={"code": "25", "msg": "Invalid signature"})

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressAuthError):
            await build().call("aliexpress.test")

        assert attempts == 1


def _refusing(body: dict[str, Any], *, status: int = 200, headers: dict[str, str] | None = None):
    """A handler that always refuses, and the number of times it was asked."""
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(status, json=body, headers=headers)

    return handler, asked


#: Hand-written; see ``TestQuotaRefusedByAliExpress``.
_APP_LIMIT: dict[str, Any] = {
    "error_response": {"type": "ISV", "code": "AppApiCallLimit", "request_id": "r-1"}
}


class TestQuotaRefusedByAliExpress:
    """Production, 47 hours to 2026-12-23: 987 ``AppApiCallLimit`` answers were
    recorded as ``aliexpress_invalid_response`` and never waited out.

    **The ``AppApiCallLimit`` bodies here are hand-written.** No real one has
    been captured, so these tests show what the client does with the code, not
    what AliExpress writes next to it. The ``ApiCallLimit`` message is the
    captured one (``tests/fixtures/aliexpress/commissionorder_list_live.json``).
    """

    async def test_the_app_quota_code_is_a_rate_limit_not_an_invalid_response(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handler, _asked = _refusing(_APP_LIMIT)
        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError) as refused:
            await build().call("aliexpress.ds.product.get")

        assert refused.value.code == "aliexpress_rate_limited"
        assert refused.value.upstream_code == "AppApiCallLimit"
        assert refused.value.retryable is True

    async def test_a_refusal_that_states_no_wait_still_names_one_and_says_it_is_a_guess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a wait a task falls back to three retries within seconds."""
        handler, _asked = _refusing(_APP_LIMIT)
        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError) as refused:
            await build().call("aliexpress.ds.product.get")

        assert refused.value.retry_after_seconds == client_module.UNSTATED_RATE_LIMIT_WAIT_SECONDS
        assert refused.value.retry_after_is_estimate is True

    async def test_a_limit_of_unknown_length_is_asked_once_not_hammered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It may be a cap that stays shut for hours; repeating the call a few
        seconds apart would only add refused calls."""
        handler, asked = _refusing(_APP_LIMIT)
        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError):
            await build().call("aliexpress.ds.product.get")

        assert len(asked) == 1

    async def test_the_wait_aliexpress_states_is_the_wait_reported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        handler, asked = _refusing(
            {
                "error_response": {
                    "type": "ISV",
                    "code": "ApiCallLimit",
                    "msg": "Api access frequency exceeds the limit. this ban will last 1 seconds",
                    "request_id": "2140d6a517855321087302643",
                }
            }
        )
        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError) as refused:
            await build().call("aliexpress.ds.commissionorder.listbyindex")

        assert refused.value.retry_after_seconds == 1
        assert refused.value.retry_after_is_estimate is False
        # A one-second ban is worth waiting out in place.
        assert len(asked) > 1

    async def test_a_short_stated_ban_is_slept_through_before_asking_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slept: list[float] = []

        async def record(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(client_module.asyncio, "sleep", record)
        handler, _asked = _refusing(
            {"error_response": {"code": "ApiCallLimit", "msg": "this ban will last 7 seconds"}}
        )
        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError):
            await build().call("aliexpress.test")

        assert slept and min(slept) >= 7

    async def test_a_long_stated_ban_is_handed_to_the_caller_not_slept_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An hour asleep inside a request or a worker helps nobody."""
        slept: list[float] = []

        async def record(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(client_module.asyncio, "sleep", record)
        handler, asked = _refusing(
            {
                "error_response": {
                    "code": "AppApiCallLimit",
                    "msg": "this ban will last 3600 seconds",
                }
            }
        )
        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError) as refused:
            await build().call("aliexpress.test")

        assert refused.value.retry_after_seconds == 3600
        assert refused.value.retry_after_is_estimate is False
        assert len(asked) == 1 and slept == []

    @pytest.mark.parametrize(
        ("headers", "seconds", "estimate"),
        [
            ({"Retry-After": "7"}, 7, False),
            ({}, client_module.UNSTATED_RATE_LIMIT_WAIT_SECONDS, True),
            # An HTTP date is a legal Retry-After; it is not read as seconds.
            (
                {"Retry-After": "Wed, 23 Dec 2026 07:28:00 GMT"},
                client_module.UNSTATED_RATE_LIMIT_WAIT_SECONDS,
                True,
            ),
        ],
        ids=["seconds", "absent", "http-date"],
    )
    async def test_an_http_429_reports_its_header_or_the_estimate(
        self,
        monkeypatch: pytest.MonkeyPatch,
        headers: dict[str, str],
        seconds: int,
        estimate: bool,
    ) -> None:
        handler, _asked = _refusing({}, status=429, headers=headers)
        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))

        with pytest.raises(AliExpressRateLimitError) as refused:
            await build().call("aliexpress.test")

        assert refused.value.retry_after_seconds == seconds
        assert refused.value.retry_after_is_estimate is estimate


class TestBackoff:
    def test_backoff_grows_with_each_attempt(self) -> None:
        # Jittered, so compare ceilings across many samples rather than one pair.
        early = max(compute_backoff(0, base_seconds=1, max_seconds=60) for _ in range(200))
        late = max(compute_backoff(4, base_seconds=1, max_seconds=60) for _ in range(200))
        assert late > early

    def test_backoff_respects_the_ceiling(self) -> None:
        for _ in range(200):
            assert compute_backoff(20, base_seconds=1, max_seconds=30) <= 30

    def test_backoff_is_jittered(self) -> None:
        """Without jitter, every client retries in lockstep and re-floods a
        recovering provider."""
        samples = {compute_backoff(3, base_seconds=1, max_seconds=60) for _ in range(50)}
        assert len(samples) > 1


class TestCreateCallsAreNeverRepeated:
    """Track F review C1: the client retried every retryable error, so a
    timeout or 5xx on ``aliexpress.ds.order.create`` could be sent up to four
    times and buy the goods four times."""

    @pytest.mark.parametrize(
        "fail",
        [
            lambda request: httpx.Response(503, text="busy"),
            lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)),
        ],
        ids=["server_error", "read_timeout"],
    )
    async def test_retry_false_sends_exactly_once(
        self, monkeypatch: pytest.MonkeyPatch, fail: Any
    ) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return fail(request)

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))
        with pytest.raises(AliExpressError):
            await build().call("aliexpress.ds.order.create", {"p": "1"}, retry=False)
        assert len(sent) == 1

    async def test_ordinary_calls_still_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(503, text="busy")

        monkeypatch.setattr(client_module.httpx, "AsyncClient", mock_client(handler))
        with pytest.raises(AliExpressError):
            await build().call("aliexpress.ds.product.get", {"p": "1"})
        assert len(sent) > 1
