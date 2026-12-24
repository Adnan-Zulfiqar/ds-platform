# Track E7 W4b — live WooCommerce orders by webhook

Status: **implemented; verified against a faked WooCommerce API only.**

## What it does

- **On connect,** when `WOOCOMMERCE_WEBHOOK_CALLBACK_BASE` is https,
  DropPilot registers `order.created` and `order.updated` webhooks on the
  store. Their delivery URL is `<base>/<tenant id>/<store id>`.
  - Each store gets its own signing secret, kept with its encrypted keys.
  - The webhook ids are recorded in `stores.settings.woocommerceWebhookIds`.
- **On delivery,** the HMAC-SHA256 signature (`X-WC-Webhook-Signature`) is
  checked against that store's secret. The order is then **re-fetched** from
  the store with `GET /orders/{id}` and upserted, exactly as the W4a import
  does.
- **WooCommerce's unsigned creation ping** (`webhook_id=…`) is acknowledged
  and does nothing.
- **On reconnect or disconnect,** the old webhooks are deleted, best effort.
- **Every hour** (`woocommerce.import_orders_all`, 17 minutes past), each
  connected store with order sync switched on has its webhooks checked and
  its orders of the last two days imported. See "Orders without a click"
  below.

## Orders without a click

Production ran without `WOOCOMMERCE_WEBHOOK_CALLBACK_BASE`, so the stores
connected there had no webhooks, and orders arrived only when someone pressed
"Import recent orders". Two things now cover that.

**Webhooks for a store that is already connected**
(`WooCommerceConnectionService.ensure_webhooks`). It reads the store's
webhook list and changes only what is wrong:

| The store has | What happens |
|---|---|
| nothing of ours | both webhooks are created |
| both, active, and we hold the secret | nothing; no write to the store |
| one of ours switched off (WooCommerce does this after five failed deliveries) | it is set back to active |
| ours, but no secret saved here | the same webhooks are given a new secret; none is added |
| a second copy of one of ours | the copy is deleted |
| ours at an address that is no longer configured | deleted and created at the current one |
| another application's webhooks | left alone |

"Ours" means the delivery URL ends in `/<tenant id>/<store id>`. The saved
ids are not used for this: they are lost if the store accepts a registration
and the transaction recording it fails, and going by them would then add a
second pair.

**An hourly import** as the backstop for a delivery that never came. It is
the same upsert the webhook and the button use, so an order that arrived by
webhook is updated, not added.

Decisions:

- **Which workspaces.** The job fans out one task per trial or active
  workspace, found in the `tenants` table (`TenantRepository.active_ids`).
  Each task then lists its own stores through the scoped `StoreRepository`.
  Finding "workspaces that have a WooCommerce store" in one query would read
  `stores` across tenants, which needs a class on the closed list in
  CLAUDE.md §4. None was added. The cost is one small task per workspace
  per hour, and one indexed query for a workspace with no WooCommerce store.
- **The order sync switch.** A store with `order_sync_enabled` off is
  skipped: no import and no webhook registration. An operator's pause
  (`sync_paused_at`) does not stop it; that pause is about price and stock.
- **One store failing** (unreachable, key revoked) is logged
  (`woocommerce_scheduled_import_failed`) and left for the next hour. The
  other stores of the workspace are still imported.
- **17 minutes past, by the clock.** The other beat entries are intervals
  counted from when beat started, so they all fire in the same minute. A
  clock time keeps this one out of that burst, except when beat happens to
  start at 17 past.

Known limitations:

- The webhook receiver does not look at `order_sync_enabled`. A store whose
  switch is turned off after its webhooks were registered keeps delivering,
  and those orders are still saved. Nothing removes its webhooks.
- A store with more than 500 webhooks is not checked; it is reported as
  failed rather than registered on top of a list that was not read in full.
- The import reads at most 500 orders per store per run (ten pages of 50).
- If a webhook and the hourly import insert the same new order at the same
  instant, the unique constraint refuses one of them, and the other has
  saved the order. If the task was the one refused, it is retried and
  updates the row. If the delivery was, it gets an error once; WooCommerce
  does not send it again and does not need to. No duplicate is possible.

## Decisions (D-014)

- **Tenant in the URL.** The tenant only narrows a scoped lookup, and the
  signature authorises the delivery. A forged or swapped tenant, an unknown
  store, a missing signature and a wrong signature all get the same 401.
  There is no unscoped request-path query.
- **The payload is a doorbell.** Its contents are never written. A replayed
  or out-of-order delivery cannot overwrite newer state, so there is no
  replay cache to fail open or closed. The cost is one extra API call per
  delivery.
- **https only.** In development the base is `http://localhost…`, so nothing
  is registered and orders come in through "Import recent orders" instead.
- **Best-effort registration.** A store that refuses webhooks (an older
  WooCommerce, or a key without permission) still connects. Its
  `last_error` explains this and points to the manual import.

## Configuration

`WOOCOMMERCE_WEBHOOK_CALLBACK_BASE` must be the public https address of
`/api/v1/integrations/woocommerce/webhooks`. It is in `.env.example` and the
Lightsail example.

On the production server the value is
`https://whiteto.com/api/v1/integrations/woocommerce/webhooks`
(`api.whiteto.com` answers 404 for this path; reported by the owner,
2026-12-24, not probed from here). After it is set and the API, worker and
beat are restarted, the next hourly run registers the webhooks of every
connected store. To do it at once:

```bash
celery -A app.workers.celery_app call woocommerce.import_orders_all
```

## Verified

`tests/integration/test_woocommerce_webhooks.py` covers:

- registration at a URL naming the tenant and store, with that store's
  secret;
- a signed delivery re-fetching the order, so the store's state wins over
  the payload;
- a wrong signature, a missing signature, a forged tenant and an unknown
  store all getting 401 and writing nothing;
- the ping being acknowledged;
- reconnect and disconnect removing the old webhooks;
- no registration without an https base;
- a store that refuses webhooks still connecting.

`tests/unit/test_woocommerce_webhook_signature.py` covers the signature
check itself.

`tests/integration/test_woocommerce_orders_arrive_automatically.py` covers:

- an already connected store getting its webhooks, and a delivery signed
  with the new secret being accepted;
- a second and third run writing nothing to the store;
- webhooks the store has but this side never recorded being adopted, not
  doubled;
- a switched-off webhook, a duplicate and an old address being repaired, and
  another application's webhook being left alone;
- a store that refuses being reported without an exception, and the message
  clearing once it works;
- the hourly run importing orders, not duplicating one that came by webhook,
  skipping a store with order sync off, touching only the bound workspace's
  stores, and carrying on past an unreachable store.

`tests/unit/test_woocommerce_scheduled_orders.py` covers the schedule, the
fan-out, the tenant context and the workspace query.

## Not verified

- A real store delivering to a public deployment (owner item, once deployed).
- Anything against a real WooCommerce: the webhook list, the `PUT` that
  re-activates a webhook and replaces its secret, and the delete are tested
  against the fake only. They follow the documented REST API v3.
- The tasks under a real broker and beat.
