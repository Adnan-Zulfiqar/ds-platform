# Track E7 W3 — WooCommerce price and stock follow the draft

Status: **event-driven push implemented; scheduled sweep not built
(needs approval).** Verified against a faked WooCommerce API only.

## What it does

When a committed change can move a product's price or stock, the published
WooCommerce product is updated with **absolute** values: `regular_price`,
`stock_quantity` and `manage_stock`. The changes that trigger it are:

- a product or draft edit;
- a pricing apply;
- an inventory or supplier sync.

Because the values are absolute, a task that runs twice (at-least-once
delivery) sends the same numbers twice and nothing drifts.

**A variable product is updated variation by variation** (2026-12-17). A
listing with a variation map was published as a variable product, and the
push is one `POST /products/{id}/variations/batch` carrying an `update` per
variation with that variant's own price and stock. The sync switches apply
to each update the same way. It writes only variations the last publish
recorded:

- a variant enabled since then is not on the store yet and waits for the
  next publish, which is what creates variations;
- a variant disabled or removed since then is sent stock 0 (when stock sync
  is on), so it stops selling at once; the next publish switches it off.

- **Recorded on the listing (ERROR, with the reason):**
  - a simple listing whose draft has since gained variants ("publish it
    again");
  - a refused variation, for example one deleted in WordPress;
  - no price;
  - the wrong currency;
  - the store's own refusal;
  - a disconnected, unverified or key-rejected store ("reconnect").
- **Raised, so the Celery task retries with backoff:** the store is
  unreachable or returns a 5xx. The listing is left as it was.

## The store's sync switches (2026-12-17)

Every store has `pricing_sync_enabled` and `inventory_sync_enabled`. They
were stored and ignored. `WooCommercePriceQuantitySync.push` now reads them
per listing:

| Price sync | Stock sync | Sent |
|---|---|---|
| on | on | `regular_price`, `manage_stock`, `stock_quantity` |
| off | on | `manage_stock`, `stock_quantity` |
| on | off | `regular_price` |
| off | off | nothing; the listing row is not touched |

- **Enforced in the push, not where pushes are queued.** Every trigger
  (edit, pricing apply, inventory sync, supplier refresh) ends in this one
  method, so one check covers them all and a new trigger cannot forget it.
  A push for a switched-off store costs the queries that find the listing
  and makes no request.
- **A skipped listing is not a failed one.** Its status, `last_synced_at`
  and `last_error` stay as they were.
- **With price sync off, a missing or wrong-currency price does not fail the
  stock push.** It is not being sent.
- **Publishing is not gated.** A publish the merchant starts sends price and
  stock once, whatever the switches say.
- **Where the merchant sets them:** the WooCommerce card in Settings >
  Integrations (`PATCH /stores/{id}`, owner or admin). A member sees them
  read-only.

Not enforced: `order_sync_enabled`, and both switches on Shopify and eBay.

## Decision: one dispatcher, not a third copy

The after-commit hook `push_price_quantity_after_commit` lived in the eBay
task module and queued only eBay pushes. It moved to
`app/tasks/integrations/channels.py` and now queues **both** channels' tasks
on commit. The five call sites changed one import line each.

Each channel's task finds that channel's listings for the product. A product
with no WooCommerce listing costs one indexed query and makes no call.
Shopify keeps its own push path, which is unchanged.

## Not built: the six-hourly backstop sweep

eBay has a sweep (B-011) that re-sends every listing's values in case an
event push was lost. A WooCommerce sweep would need the same thing:

- an unscoped, ids-only class listing the workspaces that have WooCommerce
  stores;
- an entry on CLAUDE.md §4's closed list;
- explicit owner approval.

It is recorded as an open question (B-016) and is not built. Until then, a
lost event push is corrected by the next change to that product, or by
publishing again.

## Verified

- `tests/integration/test_woocommerce_price_quantity.py` covers:
  - absolute values sent, and idempotent on a repeat;
  - a wrong currency recorded with nothing sent;
  - a disconnected store asking for a reconnect;
  - the store's refusal recorded on the listing;
  - an unreachable store raising, with the listing untouched;
  - a product with no listing making no call.
  - both switches off sending nothing and leaving the listing alone;
  - price off sending stock only, stock off sending price only;
  - price off not failing the stock over a currency mismatch;
  - a publish still sending both with the switches off;
  - the switches being set through `PATCH /stores/{id}`.
- `tests/integration/test_woocommerce_variable_products.py` covers the
  variation push: each variation's own price and stock, idempotent on a
  repeat; price off, stock off and both off; a variant disabled since the
  publish going to stock 0; a variant enabled since waiting for a publish;
  a variation deleted in WordPress recorded on the listing; a wrong
  currency sending nothing.
- `frontend/tests/e2e/woocommerce-connect.spec.ts` checks the switches on
  the card (mocked API): each change sends one field, the box shows the
  server's value, and a member cannot change them.
- `tests/unit/test_channel_price_quantity_dispatch.py` checks that one
  commit queues eBay and WooCommerce once each, that nothing is queued before
  the commit or for an empty list, and that a broker outage is swallowed.
