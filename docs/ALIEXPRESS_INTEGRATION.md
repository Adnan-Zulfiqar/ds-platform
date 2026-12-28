# AliExpress integration

How a tenant authorizes DropPilot's AliExpress application, how seller tokens
are protected, and why each decision was made that way.

**Merchants never enter an AliExpress App Key or App Secret.** Those belong to
DropPilot's developer application (`ALIEXPRESS_APP_KEY` /
`ALIEXPRESS_APP_SECRET`). Tenants only complete AliExpress consent.

> ## ⚠️ Verification status
>
> A **documentation review** was completed in Phase 3.5 and found and fixed one
> genuine defect (the signing path prefix — see
> [Verification log](#verification-log)).
>
> **No request has ever been sent to AliExpress.** Everything below is verified
> against documentation and reference implementations, not against the live
> gateway.
>
> Two infrastructure fixes cleared the remaining blockers:
>
> * **Callback routing** — registered at
>   `https://api.whiteto.com/api/v1/integrations/aliexpress/callback`, forwarded
>   to the local backend by a Cloudflare Tunnel.
> * **Webhook routing** — register
>   `https://api.whiteto.com/api/v1/integrations/aliexpress/webhook` separately.
>   The tunnel must forward this path as well; it is not the OAuth callback.
> * **Redis protocol** — local Redis ports that reject RESP3's `HELLO` command
>   now connect with RESP2. Without that, the OAuth `state` store and rate
>   limiter failed on every request.
> * **Callback authentication** — the callback no longer requires a Bearer
>   token. The browser arrives from AliExpress without one; tenant binding comes
>   from the server-side OAuth `state` issued during `/connect`.
>
> **Still unverified against the live gateway.** Use
> `backend/scripts/verify_aliexpress.py` or the application UI to complete the
> first live OAuth round trip. See [Running live verification](#running-live-verification).

## Contents

1. [Architecture](#architecture)
2. [OAuth flow](#oauth-flow)
3. [Webhook flow](#webhook-flow)
4. [Credential handling](#credential-handling)
5. [Security model](#security-model)
6. [API client](#api-client)
7. [Rate limiting](#rate-limiting)
8. [Background tasks](#background-tasks)
9. [Configuration](#configuration)
10. [Correcting the contract](#correcting-the-contract)
11. [Known limitations](#known-limitations)

---

## Architecture

```
app/integrations/aliexpress/
├── exceptions.py   typed failures, each declaring whether it is retryable
├── schemas.py      wire models (theirs) and API models (ours)
├── auth.py         request signing + OAuth state
├── webhook.py      inbound push notifications (separate from OAuth callback)
├── client.py       the only code that talks to AliExpress over the network
└── service.py      connection lifecycle; knows nothing about HTTP
```

Layering matches the rest of the platform:

```
router → service → client → AliExpress
              ↓
         repository → PostgreSQL
```

**No AliExpress logic appears in a router.** Endpoints depend on the service,
which is why the same flows are driven by a Celery task without duplication —
the health check calls `AliExpressService.check_health` directly.

The client is the only place `httpx` appears. Callers never see a status code or
an AliExpress error string; they see a typed exception. That boundary is what
makes the rest of the application testable without a network.

---

## OAuth flow

```
1. POST /api/v1/integrations/aliexpress/connect     (admin or owner)
      ├─ platform ALIEXPRESS_APP_* credentials only (never from the client)
      ├─ connection created as `pending` (no app secret on the row)
      ├─ random `state` stored in Redis with a TTL
      └─ returns authorization URL

2. Browser → AliExpress consent screen (seller login / approve)

3. GET /api/v1/integrations/aliexpress/callback?code=…&state=…
      ├─ state looked up and DELETED (single use)
      ├─ tenant restored from Redis state (no Bearer required)
      ├─ code exchanged for tokens, signed with platform app secret
      ├─ seller access/refresh tokens encrypted, status → `connected`
      └─ 303 redirect back into the application
```

### Why `connect` is a POST, not a GET

It has side effects — it creates a pending connection row and issues a
single-use OAuth `state` — so it is not safe as a cacheable GET. The response
carries the authorization URL for the client to navigate to. App secrets never
appear in the request body or URL.

### Why the `state` parameter is not optional

**This is the CSRF defence for the OAuth redirect.** Without it, an attacker can
complete a consent flow with *their own* AliExpress account and deliver the
resulting code to a victim's browser. The victim's workspace would then be bound
to the attacker's supplier account, and every order the victim fulfils would be
placed through it — with the attacker choosing the products, the prices, and
where the money goes.

Three properties make it work:

* **Random.** 256 bits from `secrets`, never `random`.
* **Server-side.** The binding (which tenant and user began the flow) lives in
  Redis. Putting the tenant id inside the token would let a caller edit it.
* **Single use.** Deleted on lookup, so a replayed callback fails.

**It fails closed.** If Redis is unavailable the flow refuses to start, because
a state that cannot be stored cannot be verified on return — and an unverifiable
callback is exactly what the defence exists to prevent.

### Why the callback does not require a Bearer token

AliExpress redirects the user's browser here after consent. That navigation
carries no `Authorization` header — only the `code` and `state` query
parameters. Requiring a Bearer token would make every real OAuth round trip fail
with 401.

The CSRF defence does not depend on session authentication on return. During
`/connect`, an authenticated admin stores credentials and receives a random
`state` token bound to their tenant in Redis. On callback, that token is looked
up, consumed, and used to bind tenant context before the code is exchanged.
An attacker who does not know the state cannot attach a connection to a victim's
workspace.

### Why the callback redirects instead of returning JSON

The browser arrives directly from AliExpress's consent screen, so the user must
end up on a page. Failures redirect too, carrying a short reason
(`?aliexpress=denied|failed|invalid`) drawn from a fixed vocabulary this
application controls — never an upstream message, which could be reflected into
the page.

---

## Webhook flow

AliExpress can push order and shipping notifications. These are **not** OAuth
callbacks — they arrive as `POST` requests with a JSON or form-encoded body.

```
POST /api/v1/integrations/aliexpress/webhook
      ├─ parse body (JSON or form-urlencoded)
      ├─ log payload for inspection
      └─ return HTTP 200 {"status": "received"} immediately
```

### Why this is separate from the OAuth callback

| | OAuth callback | Webhook |
|---|---|---|
| Method | `GET` | `POST` |
| Caller | User's browser after consent | AliExpress servers |
| Purpose | Exchange an authorization code | Push order/shipping events |
| Response | `303` redirect into the app | `200` JSON acknowledgement |

Reusing the callback URL would conflate two different contracts and break one of
them the first time AliExpress POSTs while the browser expects a redirect.

### Registration URL

Configure this in the AliExpress developer console (not the OAuth redirect URI):

```
https://api.whiteto.com/api/v1/integrations/aliexpress/webhook
```

The Cloudflare Tunnel must forward this path to the local backend, the same way
it forwards the OAuth callback. A request that never reaches this application
returns 404 from the tunnel edge.

### Security status (Phase 7)

AliExpress has not published a confirmed signing scheme for this push endpoint.
DropPilot implements a **documented dual mode**:

| Mode | When | Behaviour |
|---|---|---|
| HMAC | `ALIEXPRESS_WEBHOOK_SECRET` set | HMAC-SHA256 over raw body; invalid/missing → **401** |
| Shed | secret unset (default) | No signature check; per-IP shed limiter; still **200** |

In both modes:

- Replay protection rejects duplicate message ids (Redis NX).
- Logs record field *names* and counts, never customer payload values.
- **Order state is never mutated** from webhook payloads — polling sync remains
  the source of truth until a production secret matches real AliExpress
  deliveries.

See `app/integrations/aliexpress/webhook_security.py`.

---

## Credential handling

| Value | Storage | Why |
|---|---|---|
| Platform `app_key` / `app_secret` | Environment only | DropPilot's developer app; never per-tenant, never returned |
| Connection `app_key` | Plaintext on row | Public identifier of the platform app used at connect time |
| Connection `encrypted_app_secret` | **Unused (NULL)** | Migration `0009`; secret is not tenant data |
| `access_token` | **Fernet ciphertext** | Seller grant; must be recoverable to call APIs |
| `refresh_token` | **Fernet ciphertext** | Same |

**Encryption, not hashing.** Passwords are hashed because they only need
verifying. Seller tokens must be *recovered* to sign outbound requests.

**Fernet** — AES-128-CBC with an HMAC-SHA256 tag and a random IV per message.
Authenticated, so tampering is detected rather than yielding wrong plaintext;
randomised, so encrypting the same token twice gives different ciphertext and an
observer cannot tell which tenants share a credential.

### Key rotation

Keys are configured **newest first** in `SECURITY_ENCRYPTION_KEYS`. Encryption
always uses the first; decryption tries each in turn.

```
1. Prepend a new key.          Old values still decrypt.
2. Re-encrypt stored rows.     `encryption.rotate()` per row.
3. Remove the old key.         Nothing references it any more.
```

There is no window in which existing data cannot be read, which is what makes
rotation possible without downtime.

### Nothing returns a credential

The response models in `schemas.py` **have no field capable of holding one** —
not the secret, not a token, not even a masked token. A credential cannot leak
through the API because there is nowhere to put it. `_to_read_model` in the
router copies fields explicitly rather than validating the ORM object wholesale,
so adding an encrypted column to the model can never cause it to appear in a
response.

Covered by tests that assert the absence directly, at both the API and browser
levels.

---

## Security model

| Concern | Mechanism |
|---|---|
| Credentials at rest | Fernet, key from environment, rotation supported |
| Credentials in transit | TLS to AliExpress; the secret is an HMAC key, never a transmitted parameter |
| Credential exposure via API | Structurally impossible — no response field exists |
| CSRF on the OAuth redirect | Single-use, server-side, random `state`; fails closed |
| Cross-tenant access | Tenant-scoped repository; the connection table is unique per tenant |
| Privilege | `connect` and `disconnect` require admin or owner; `status` is readable by any role |
| Credential retention | Disconnect **deletes the row** — see below |
| Log exposure | No credential, ciphertext, or response body is logged; only endpoint, outcome, and upstream error code |

### Why disconnect hard-deletes

Everything else in this platform soft-deletes. This does not.

A customer who disconnects has asked us to forget their credentials. Retaining
an encrypted copy is retention they did not request, and it enlarges the blast
radius of any future key compromise for no benefit. The *event* is recorded in
the application log; the secret is not kept.

---

## API client

Three behaviours worth knowing, each easy to get wrong and expensive to get
wrong.

**AliExpress reports failure inside HTTP 200.** The body is inspected on every
response regardless of status. Trusting the status code alone means treating a
rejected signature as success and storing a token that does not exist.

**Only transient failures are retried.** Every exception declares `retryable`.
A timeout or 5xx is retried with exponential backoff and **full jitter**; a
rejected app secret is not. Retrying a wrong secret three times wastes quota and
delays telling the user what they must fix.

The jitter matters: when a provider has an outage every pending request fails at
once, and without it they all retry at the same instant and arrive as a
synchronised wave — which is what stops the provider recovering.

**Credentials never reach a log.** Failures are logged by endpoint, outcome, and
upstream error code. Never the request parameters (which carry the app key and
signature) and never the response body (which carries tokens).

### A refused refresh token: "needs reconnect" (2026-12-17)

Observed live on the owner's stack: `POST /rest/auth/token/refresh` answered
`IllegalRefreshToken`. Nothing can refresh that grant; only the merchant
authorising again can.

| Refresh outcome | Connection status | Raised |
|---|---|---|
| Success | `connected` | - |
| Refused: an auth error, or any documented non-retryable upstream code | `expired` | `AliExpressReconnectRequiredError` (409 `aliexpress_reconnect_required`) |
| Transient: timeout, 5xx, quota | unchanged | the transient error |
| Unreadable answer, no upstream code | `error` | `AliExpressResponseError` |
| Access token lapsed and there is no refresh token | `expired` | `AliExpressReconnectRequiredError` |

Three decisions:

- **`expired` is sticky and checked first.** `refresh_if_needed` raises
  without a network call while the connection is `expired`. Before, it never
  read the status, so every product refresh repeated the dead call.
  `begin_connection` (the merchant reconnecting) is the only thing that
  clears it.
- **The state is committed separately.** The caller raises straight after,
  and both the request dependency and `transaction()` roll back on an
  exception, which would discard the status and restart the loop.
  `_require_reconnect` writes it on an independent session first, then in
  the caller's session. The order avoids the caller's own row lock; a 3 s
  `lock_timeout` covers a caller that already changed the row. Best-effort:
  a failure to persist is logged and does not replace the reconnect error.
- **Sync jobs skip, once per run.** They ask
  `AliExpressService.catalog_needs_reconnect()` (one indexed read, no
  network). It is `False` whenever `ALIEXPRESS_CATALOG_ACCESS_TOKEN` is set,
  because catalogue calls then do not use the merchant's grant.

| Job | Behaviour while a workspace needs a reconnect |
|---|---|
| `products.sweep_stale` (not scheduled since 2026-12-22) | its products are left out; one `product_sweep_skipped_reconnect_required` line with the workspace count |
| `products.sync_one` | returns without a call; the product is not marked `unavailable` |
| `inventory.sync` (not scheduled since 2026-12-22) | fans out to `connected` workspaces only; a workspace that turns out to need a reconnect is skipped with one `inventory_sync_skipped_reconnect_required` line |
| an inventory run that meets the refusal part-way | stops, is recorded `failed` with the code, one notification linking to Integrations |

The merchant sees it on the AliExpress card ("Reconnect required", with our
message) and on Home (attention item and the "Reconnect AliExpress" next
step). Both already rendered `expired`; no new screen was added.

Only `IllegalRefreshToken` is named in the client. Other refresh-token codes
are not guessed; the "any documented non-retryable code" rule covers them.

---

## Rate limiting

Two separate limiters, protecting opposite directions:

| | `middleware/rate_limit.py` | `integrations/rate_limiter.py` |
|---|---|---|
| Protects | Us from our callers | A provider from us |
| Keyed on | Tenant, falling back to IP | Tenant **and** provider |
| On Redis failure | **Fails open** | **Fails closed** |

The opposite failure modes are deliberate. Failing open inbound keeps our own
API available during a Redis outage. Failing closed outbound is right because
exceeding a provider's quota does not just fail one request — providers throttle
or suspend an application key after sustained abuse, which takes the integration
down for **every tenant**.

Counted per tenant so one busy workspace cannot consume the whole allowance and
starve the others.

### What a background task does when the quota is spent

The limiter's refusal says when the window reopens (`retry_after_seconds`).
`BaseTask.retry` (`app/workers/base.py`) reschedules the task for that moment
plus up to 5 seconds of spread, and allows 12 such waits instead of the
ordinary 3 retries. Before 2026-12-22 the refusal went through the ordinary
exponential backoff: three retries within a few seconds, all inside the same
window, then `task_failed_permanently`.

### When AliExpress itself refuses for quota

The codes read as "over quota" are `7`, `15`, `ApiCallLimit`, `AppCallLimit`,
`AppApiCallLimit` and `ServiceCallLimit`, and an HTTP 429. `AppApiCallLimit`
was missing until 2026-12-24: production answered it 987 times in 47 hours,
each was recorded as `aliexpress_invalid_response` (not retryable), and 1,074
imports failed on 2026-12-23.

**How long the limit lasts is read from the refusal, not assumed.**

| The refusal | Wait reported | In the client | In a background task |
|---|---|---|---|
| states a ban of up to 30 seconds ("this ban will last N seconds", or `Retry-After`) | that ban | slept through and the call repeated, up to 3 times | that ban, if the client gave up |
| states a longer ban | that ban | raised at once | that ban, at most 15 minutes at a time |
| states nothing | 60 seconds, **marked as an estimate** | raised at once: one call, no repeats | 60 seconds, doubling on each further refusal, at most 15 minutes |

**What is known and what is not.** `ApiCallLimit` is a per-second frequency
limit: the response captured live says "Api access frequency exceeds the
limit. this ban will last 1 seconds"
(`backend/tests/fixtures/aliexpress/commissionorder_list_live.json`). For
`AppApiCallLimit` nothing in this repository says: no response was captured,
no AliExpress document is recorded, and the log line did not include the
message. It may be the same kind of limit or a cap that reopens once a day.
The doubling wait is the answer to not knowing: a per-second limit costs one
minute, and a cap that lasts hours is asked 12 times over about 2 hours 15
minutes (60, 120, 240, 480 seconds, then 8 times 15 minutes) instead of 12
times in 12 minutes. After the 12th the task fails permanently, now with
`aliexpress_rate_limited` as the reason.

Each such refusal is now logged as `aliexpress_rate_limited_upstream` with
`upstream_code` and `stated_wait_seconds` (empty when none was stated), so the
worker log of the next occurrence settles which kind of limit it is.

On a request path (a merchant importing one product) the refusal is not
waited for: the merchant gets `aliexpress_rate_limited` and retries.

### Imported products are not resynced on a schedule

Owner decision, 2026-12-22: a product is imported once. Its price, stock and
variants are fetched from AliExpress again only when the merchant asks:
`POST /products/{id}/sync`, `POST /inventory/sync`, or an automation rule the
merchant created. Until then beat ran `products.sweep_stale` every 12 hours
and `inventory.sync` every 6 hours; both are off the schedule. The tasks are
still registered and can be sent by hand. The order sync
(`orders.sync_all`) and the tracking sync stay scheduled: they follow orders,
not products.

Trade-off: a supplier price or stock change is no longer noticed
automatically. A listing can stay on a sales channel at an old price, or in
stock after the supplier has sold out, until the merchant refreshes it.

Known limitations:

- Quota waits and ordinary failures share Celery's one retry counter. A task
  that has waited for the quota more than 3 times and then fails for another
  reason is not retried again.
- A refusal from AliExpress that states no wait gets an estimated one (see
  "When AliExpress itself refuses for quota"). If `AppApiCallLimit` turns out
  to be a daily cap, a task still asks 12 times and then fails; it does not
  wait for the cap to reopen.
- No single wait is longer than 15 minutes (`QUOTA_WAIT_MAX_SECONDS`): a
  waiting task is a delivery RabbitMQ holds unacknowledged, and its
  `consumer_timeout` (30 minutes by default, from RabbitMQ's documentation,
  not measured on this stack) closes the channel past that. A stated ban
  longer than 15 minutes is therefore asked again early.
- A refusal with no stated wait is no longer repeated inside the client, so a
  merchant's own request fails at once where it used to be retried for a few
  seconds.
- Each refused attempt at an import records its own failed row in Import
  history (read from `ProductImportService._fail`, not observed), so a
  product that waits several times shows several.
- A manual inventory sync and the automation runner refresh products in a
  loop inside one request or task and are not paced. Past the quota, the
  remaining products in that run are recorded as failed for that run, and a
  background task running at the same time waits rather than fails, up to
  the 12 waits.
- The configured quota (`ALIEXPRESS_RATE_LIMIT_REQUESTS`, default 60 per 60
  seconds) is this platform's own conservative figure. It was not raised: no
  documented AliExpress limit is recorded in this repository to compare it
  with.

---

## Background tasks

`app/tasks/integrations/aliexpress.py`

| Task | Purpose |
|---|---|
| `integrations.aliexpress.health_check` | Refresh a near-expiry token; record whether the connection is usable |
| `integrations.aliexpress.sweep_health_checks` | Find connections nearing expiry and fan out a check for each |

**Tenant context is bound per connection, not per task.** The sweep runs on no
tenant's behalf; each connection belongs to exactly one. Binding inside the loop
keeps every scoped query correct, and clearing it afterwards stops one tenant's
context leaking into the next iteration — worker threads are reused.

Tasks are idempotent, which they must be: `task_acks_late` gives at-least-once
delivery, so any task can legitimately run twice.

Integration work routes to its own `integrations` queue, because it is bounded
by a third party's latency rather than our capacity. A supplier having a slow
morning must not delay anything else.

**Nothing schedules the sweep yet.** Celery beat configuration belongs with the
phase that needs regular synchronisation.

---

## Configuration

```bash
# Required for any credential storage. Newest key first, comma-separated.
# Generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
SECURITY_ENCRYPTION_KEYS=<key>

# Must match the AliExpress developer console exactly, including scheme and
# any trailing slash. A mismatch is rejected before a code is issued, and the
# error appears on AliExpress's page rather than in our logs.
ALIEXPRESS_REDIRECT_URI=http://localhost:8000/api/v1/integrations/aliexpress/callback
ALIEXPRESS_FRONTEND_RETURN_URL=http://localhost:3000/settings/integrations
```

Full list in `.env.example` under the AliExpress section.

**Without `SECURITY_ENCRYPTION_KEYS` the application starts normally but
refuses to store credentials.** That is deliberate — refusing beats writing a
customer's supplier secret in plaintext because a key was missing — but it means
the failure appears at first use rather than at boot.

---

## Verification log

### Phase 3.5 — documentation review, 2026-07-31

Compared against the AliExpress Open Platform documentation and two independent
reference implementations. Note the official doc portals
(`openservice.aliexpress.com`) are JavaScript-rendered and could not be read
programmatically, so reference implementations carried most of the weight.

| Item | Result |
|---|---|
| Authorization URL and parameters | ✅ Matches |
| Signature algorithm (HMAC-SHA256, upper hex) | ✅ Matches |
| Parameter sorting | ✅ Matches |
| `sign_method` excluded from the base string | ✅ Matches |
| **API path prefix in the signature** | ❌ **Defect found and fixed** |
| Token and refresh endpoint paths | ✅ Matches |
| Token response field names | ✅ Plausible; `extra="allow"` tolerates variation |
| Error code mappings | ⚠️ Unverified — needs live failures to confirm |

#### The defect

REST-style endpoints prefix the signature base string with the API path, minus
the `/rest` routing segment. TOP-style requests to `/sync` prefix nothing —
the method travels as a parameter instead.

`AliExpressClient.call` handled this correctly, but `exchange_token` signed
**without** the prefix. Token creation and refresh would therefore have been
rejected with an invalid-signature error — at the exact moment a user finished
authorising, with nothing in the message indicating why.

Fixed by deriving the prefix from the URL in `auth.signing_path_for`, so no call
site has to remember it. Pinned by a regression test that recomputes the
signature over exactly what was transmitted and asserts it is *not* the
unprefixed form.

#### One observation worth noting

A live authorization URL seen in the wild carried `redirect_auth=true` rather
than `redirect_uri=...`. Reference implementations use `redirect_uri`, and that
is what is implemented. If authorization fails with a redirect-related error,
this is the first thing to check.

---

## Running live verification

`backend/scripts/verify_aliexpress.py` walks the flow against the real gateway.
**Credentials come from the environment and are never printed** — the script
masks every secret and reports response *shapes* rather than contents, so a
token cannot end up in a scrollback buffer or a screen recording.

```bash
# Configuration only — contacts nothing.
python scripts/verify_aliexpress.py preflight
```

```bash
# Print the authorization URL to open in a browser.
python scripts/verify_aliexpress.py authorize
```

```bash
# Exchange the code from the redirect. It is single-use and expires quickly.
ALIEXPRESS_AUTH_CODE=... python scripts/verify_aliexpress.py exchange
```

```bash
# One read-only call.
ALIEXPRESS_ACCESS_TOKEN=... python scripts/verify_aliexpress.py call
```

### Prerequisites

1. **`ALIEXPRESS_APP_KEY` and `ALIEXPRESS_APP_SECRET`** — configured, and
   confirmed to load. Note that until the `_EnvFileSettings` fix, a value
   present in `.env` was read by the root settings only: every nested group,
   this one included, ignored the file entirely and reported the credentials
   missing. If credentials ever appear absent despite being set, check that
   first.
2. **The callback must match the developer console exactly, and be reachable.**
   Registered and configured as
   `https://api.whiteto.com/api/v1/integrations/aliexpress/callback`, forwarded
   to the local backend by a Cloudflare Tunnel.

   Only that one path is forwarded. `/health`, `/docs` and every other route
   return 404 on `api.whiteto.com` and never reach this machine. That is
   sufficient — AliExpress calls nothing else — but it means the subdomain is
   not a general-purpose route to the backend.

   Set `ALIEXPRESS_CALLBACK_URL`, not `ALIEXPRESS_REDIRECT_URI`. Both are
   aliases for one field and the former wins, so a value set only in the latter
   is read and discarded.

   For the script alone, the redirect only has to be *reachable enough* for the
   browser to land somewhere: the code is in the URL and usable even if the page
   errors. For the **application** flow to work end to end, the callback must
   genuinely reach this backend.
3. **Redis must be running** for the application flow — the OAuth `state` lives
   there and the service fails closed without it. The script does not need it.

---

## Correcting the contract

If AliExpress's API differs from what is implemented here, the change is
localised by design:

| What is wrong | Where to fix it |
|---|---|
| An endpoint URL | `ALIEXPRESS_*_URL` — configuration, no code change |
| The signing algorithm | `auth.sign_request` — one function |
| Excluded signature parameters | `auth._UNSIGNED_PARAMS` |
| Error code meanings | The three frozensets at the top of `client.py` |
| Token response fields | `schemas.AliExpressTokenResponse` (already `extra="allow"`) |
| Where the token sits in the payload | `service._parse_token` |

---

## Catalogue import vs merchant OAuth

AliExpress marks `aliexpress.ds.product.get` as **authorisation-required**: an
access token must be present. That token does **not** have to be each
merchant's seller grant.

| Path | Credential | Used for |
|---|---|---|
| Platform catalog | `ALIEXPRESS_APP_KEY` / `SECRET` + `ALIEXPRESS_CATALOG_ACCESS_TOKEN` | Link → draft import, feed browse, catalogue sync |
| Merchant OAuth | Per-tenant `aliexpress_connections` tokens | Order sync, tracking, any call that acts as the seller |

`ProductImportService` calls `AliExpressService.client_for_catalog()`: platform
catalog token first; merchant OAuth only as a fallback for workspaces that
already connected. Publish still requires a **sales-channel** store (Shopify /
eBay), not AliExpress.

Operators obtain the catalog token by authorising DropPilot's AliExpress app
once with a platform dropshipper account and storing the access token in the
environment. Merchants are not asked to connect AliExpress before import.

---

## Product import destinations (`ds.product.get`)

Import uses `aliexpress.ds.product.get` with an explicit `ship_to_country`
(ISO 3166-1 alpha-2), `target_currency`, and `target_language=en`. There is
**no silent US default** — for either field.

Destination resolution order (`ImportDestinationService.resolve`):

1. Request `shipToCountry` from the Import as Draft dialog
2. Selected store’s `settings.countryCode` (or `country` / `shipToCountry`)
3. Optional platform `DEFAULT_SHIP_TO_COUNTRY` (blank by default)
4. Tenant’s last successful import destination
5. Otherwise `422 validation_error` — merchant must choose

Currency resolution order (`ImportDestinationService.resolve_currency`, M24B)
is the same shape, deliberately:

1. Request `currency`, if explicitly given
2. Selected store’s currency — **only if verified**
   (`Store.currency_last_synced_at` is set; an unsynced store’s currency is
   never trusted, same authority rule as `PricingEngine._resolve_selling_currency`)
3. The resolved destination’s mapped market currency
   (`app.integrations.aliexpress.countries.CURRENCY_BY_COUNTRY` — `GB → GBP`,
   `US → USD`; deliberately short, extend it in its own reviewed change when a
   new market is approved)
4. Tenant’s `default_currency`
5. Otherwise `422 validation_error` — merchant must choose

**Why this needed fixing.** Before M24B, every refresh/sync call path
(`POST /products/{id}/sync`, `POST /drafts/{id}/refresh`, the scheduled resync
task) omitted `currency` entirely, and the field had a hardcoded `"USD"`
schema default — so a GB-destined product silently requested USD pricing on
every refresh, regardless of its actual destination. See
`docs/ALIEXPRESS_LOCALIZED_PRICING.md` for the full trace and live evidence.

Each import attempt records `ship_to_country`, `currency`, and `result_category`
on `product_imports`. A successful import also sets
`products.import_ship_to_country`, `import_ship_to_checked_at`, and (M24B)
`products.import_currency`. Refresh/sync reuses that destination and currency
rather than re-deriving from a platform default.

**One product row per destination policy:** the catalogue keeps a single
`(tenant, source, external_id)` row. Changing destination refreshes the supplier
snapshot; it does not create a second draft per country (see M25).

### Product import errors

An empty product envelope is **not** always "not found":

| Upstream `rsp_code` / `rsp_msg` | DropPilot code | HTTP | Meaning |
|---|---|---|---|
| `605` / `ITEM_ID_NOT_FOUND` | `aliexpress_product_unavailable` | 404 | Listing gone, restricted, or not visible to this account |
| `482` / `SHIP_TO_COUNTRY_PROHIBITED` | `aliexpress_ship_to_prohibited` | 422 | Listing exists; retry with another ship-to country |
| Other empty / unusable result | `aliexpress_product_unavailable` | 404 | Treat as unavailable; do not invent a draft |

Live observation (2026-08): product `1005010486653604` returns **482** for
`ship_to_country=US` and a full product for `GB`. The dialog keeps the pasted
URL when destination fails so the merchant can change country and retry.

Publish to Shopify compares `import_ship_to_country` with the store’s configured
market country when both are known, and blocks on mismatch — GB availability
does not prove US availability.

Mandatory field for draft creation: supplier `product_id`. Optional fields
(images, SKUs, description, logistics) must not block import when present as
null/empty on an otherwise valid detail payload.

Migration notes: premium-editor `0018` is preserved on develop for Alembic stamp
compatibility; import destination columns are `0019`. Integration tests use
isolated `POSTGRES_TEST_DB` (default `droppilot_test`).

## Known limitations

1. **Never tested against the real AliExpress API.** See the banner above. The
   signing scheme, endpoints, and error codes are implemented from documentation
   and verified only against mocks.

2. **One connection per tenant.** Enforced by a unique constraint. Multiple
   supplier accounts are a real future requirement, but supporting them now
   would mean guessing how orders route between them. Relaxing this later drops
   a constraint; tightening it later would mean reconciling duplicate rows.

3. **No product, price, inventory, or order functionality.** Phase 3 is the
   connection foundation only.

4. **The sweep is not scheduled.** `sweep_health_checks` exists and works;
   nothing runs it periodically yet.

5. **Token refresh is not automatic on a 401.** The client raises
   `AliExpressTokenExpiredError` and the service refreshes proactively before
   expiry, but a request that fails mid-flight is not transparently retried with
   a new token. Worth adding when a long-running sync exists to be interrupted.

6. **Redis is required to begin a connection.** By design — the OAuth state has
   nowhere else to live. Three browser tests skip when it is unavailable; the
   backend integration suite covers the same flow with an in-process Redis.

7. **Webhook processing is stubbed.** The endpoint receives and logs payloads but
   does not yet verify signatures or update orders. See [Webhook flow](#webhook-flow).
