# Track E7 W2 — publish a draft to WooCommerce

Status: **implemented; verified against a faked WooCommerce API only.**

## What it does

In **Review & publish**, a connected WooCommerce store appears next to the
Shopify and eBay stores. Choosing it sends readiness and publish to
`/integrations/woocommerce/publish-readiness` and `/publish`, which are
admin-only like the other channels.

A draft with one enabled variant (or none) becomes a **simple**
WooCommerce product; a draft with several becomes a **variable** product
(see "Several variants" below). The simple product:

| Field | Value |
|---|---|
| Name | the draft's title |
| Description | the draft's description |
| `regular_price` | the merchant's selling price |
| Stock | managed, set to the draft's quantity |
| `sku` | `dp-<product id>` |
| Images | sent by URL on the first publish only |

## Readiness rules (`woocommerce` channel)

- **The store must be connected through the verified W1 path:** keys
  present, plus the currency stamp that only the verified connect writes.
  A store whose keys came from the generic store endpoint is refused.
- **Any number of enabled variants** (since 2026-12-17; eBay still takes
  one). The `woocommerce_multiple_variants` blocker no longer exists.
- **A selling price** in the store's verified currency. As with eBay, it is
  never the supplier's list price. With several variants, **every enabled
  variant** needs one: `price_missing` says how many do not, and
  `selling_currency_mismatch` names the other currencies.
- **At least one item in stock.** With several variants, at least one of
  them; a variant with none is listed as out of stock.
- **A title.**
- **Destination:** the same check as the other channels.
- **No image requirement.** WooCommerce accepts a product without one.

The content helpers (`offer_terms`, `listing_text`, `image_urls`) are the
ones eBay uses, imported from `app/integrations/ebay/listing_content.py`
rather than copied. Their rules are the same, and one copy keeps readiness
and publish agreeing.

## Live, or as a WooCommerce draft (2026-12-17)

`POST /integrations/woocommerce/publish` takes `asDraft` (default `false`).
The request type is WooCommerce's own (`WooCommercePublishRequest`), so the
Shopify and eBay endpoints do not accept the field.

| | `asDraft: false` (default) | `asDraft: true` |
|---|---|---|
| Create | `status: publish` | `status: draft` |
| Update | `status: publish` | no `status` sent |

**Decision: a draft-mode update does not send a status.** The category batch
runs as a Celery task with at-least-once delivery, so the same product can be
sent twice. Sending `draft` again would take a product off the storefront
that the merchant had reviewed and published in WordPress between the two
runs. The cost: draft mode cannot move a live product back to draft. That is
done in WordPress.

**The listing records what the store answered, not what was asked.**

| Store's `status` | `online_store_published` | `storefront_url` | `published_at` |
|---|---|---|---|
| `publish` | true | the permalink | set if empty |
| `draft`, `pending`, `private` | false | none | not set |

A draft's permalink is a preview address that works only for a signed-in
WordPress user, so it is not kept as a shop link. `admin_url` is the
product's WordPress edit screen, built from the connected store address.
`pending` is what a key gets back when its WordPress user may not publish.

Review & publish shows a "Save as a WooCommerce draft" checkbox when the
chosen store is a WooCommerce store.

## Several variants: a variable product (owner decision 2026-12-17)

| On the store | Value |
|---|---|
| Parent `type` | `variable`; `sku` `dp-<product id>`, as for a simple product |
| Parent stock | not managed (`manage_stock: false`); each variation keeps its own |
| Parent `attributes` | from the variants' options, each marked `variation: true` |
| One variation per enabled variant | `sku` `dpv-<variant id>`, `regular_price`, `manage_stock: true`, `stock_quantity` (through the stock setting), `attributes`, and on create `image` |

Variations are written with `POST /products/{id}/variations/batch`, at most
100 objects a request, after `GET /products/{id}/variations` has listed what
the store already has.

- **Attributes come from the variant label.** The import stores each
  AliExpress SKU's options as `Color: Beige / Material: CANVAS`. That is used
  as attributes only when every enabled variant has the same attribute names
  and no two share a combination. Otherwise the product gets one attribute,
  `Option`, whose values are the variant labels (told apart with ` (2)` when
  two read the same). The parent's attributes are replaced on every publish,
  so an attribute added to the parent in WordPress is lost on republish.
- **Republishing never duplicates.** A variation is matched by SKU, so a
  rerun, or a retry after a lost answer, updates the variation the first
  attempt made. New variants are created; existing ones updated.
- **A disabled or removed variant is switched off, not deleted.** Its
  variation is set to `private` (WordPress's "Enabled" box, unticked): it
  cannot be bought, past orders keep their link, and enabling the variant
  again brings the same variation back. Nothing is ever deleted on the store.
- **Variations the merchant added in WordPress are left alone.** Only SKUs
  starting `dpv-` are ours.
- **Variable stays variable.** A product already variable on the store is not
  turned back into a simple one when the draft is down to one variant; it
  keeps one enabled variation. A simple product does become variable when
  its draft gains variants.
- **A new live product is created as a draft, then published.** A variable
  product with no variations shows as unavailable, so on a first live
  publish the parent goes live only after its variations are written (three
  requests). If the store refuses a variation the publish fails, the parent
  stays a draft, and the next publish adopts it. On a *re*publish of a live
  product the parent is updated first, so there is a moment where a new
  variation is not there yet.
- **A refusal inside a batch fails the publish.** The batch endpoint answers
  200 with an `error` on each object it refused. Any one of them raises
  `woocommerce_rejected` with the store's message.
- **Draft mode** works as for a simple product: the parent is created as a
  WooCommerce draft and stays one; its variations are created enabled, so
  publishing the parent in WordPress is all it takes.
- **An order for a variation names the exact variant.** The order import
  reads the line's SKU: `dpv-<variant id>` sets both the product and the
  variant on the order line (through the tenant-scoped repositories), which
  is what a supplier order needs to pick the AliExpress SKU. `dp-<product
  id>` sets the product only, as before.
- `store_listings.external_variant_map` holds variant id to variation id.
  No schema change: the column existed for Shopify.

## Never two products for one draft

Before creating a product, the publish looks for an existing one in this
order:

1. The product id recorded on the listing. A product that has since been
   deleted or trashed in WordPress is skipped.
2. A store search by SKU.

A retry after a lost response therefore adopts the product instead of
creating a second one.

Two publishes of the same draft at the same moment (a double click, a second
tab) do not run side by side: the publish holds the product's row lock from
before the lookup until the listing is written, so the second waits and then
finds the listing. If it waits more than 30 s it is refused as busy.

## When the store does not answer in time (2026-12-24)

The publish runs inside the web request. Production, 1,116 publishes: median
18.9 s, 95th percentile 30.0 s, longest 140 s. The browser gave up at 30 s and
the reverse proxy at 60 s, so 218 publishes (one in five) were shown as failed
although the server usually finished them.

What changed, all of it outside the publish itself:

- **The browser waits 200 s for this one call** (`lib/woocommerce-publish.ts`).
  Every other call keeps the general 30 s.
- **The proxy waits 180 s for this one route** (`nginx/conf.d/default.conf`,
  a location nested in `/api/`). Every other API route keeps 60 s.
- **No answer is not reported as a failure.** After a timeout, a dropped
  connection or a proxy's 502/504/52x, the editor reads the product's
  listings back:
  - *First publish:* the server writes the listing row in the transaction
    that completes the publish, so a row that was absent before and is
    present now proves it. The editor re-reads every 5 s for 2 minutes and,
    when the row appears, shows the same result as an answered publish.
  - *Republish:* the row existed already, and its sync time is also moved by
    the price-and-stock push a save queues. A changed time would not prove
    the update, so nothing is claimed.
  - *Neither confirmed:* a neutral notice says the outcome is unknown, that
    the product may still appear, and that publishing again is safe. It is
    not styled or counted as an error.
- **The request is not sent again automatically.** A repeat is safe (next
  section), but repeating while WordPress is still working on the first is
  load the store did not ask for.

Limits of this fix, stated:

- **Cloudflare sits in front of the proxy** and stops waiting on its own
  schedule (100 s on most plans; the plan in use was not checked). A publish
  longer than that still loses its answer and goes down the read-back path.
- **A publish the server did not finish cannot be confirmed**, and the
  merchant waits the full 2 minutes to be told so.
- **The API worker is still occupied for the whole publish.** That is the
  cost of doing it in the request at all.

**The full fix is to run the publish in the Celery worker** and have the
editor poll a status. It was not done here because nothing existing can carry
that status: the category import and the pipeline bulk runs each own tables
shaped for their own work, and a listing row cannot say "first publish in
progress" (`external_product_id` is required, and every listing row is counted
and pushed to as a real store product). It needs a job table with its own
migration, a tenant-scoped repository, the publish errors carried across the
process boundary, two endpoints and a polling state in the editor.

## What one publish costs (measured 2026-12-22)

Every request to the store boots WordPress, so the number of requests is
the cost, and a write that carries new images is slow because WordPress
downloads each one before it answers.

| Publish | Requests |
|---|---|
| New simple product | search by SKU, create |
| New variable product | search by SKU, create, one batch per 20 variations (fewer per batch when they bring new images), and "go live" unless it stays a draft |
| Update | read by id, update; for a variable product also the variations listing and the batches |

- **The requests of one publish share one connection.** From the production
  server, six read-only calls each way to fulfilldesire.com: a median 514 ms
  per call on a new connection, 348 ms on one already open. The same test
  on shoesbit.com gave 528 ms and 316 ms.
- **A product created by this publish is not asked for its variations.** It
  has none. A retry finds the product by its listing or SKU, so it is not
  new, and the listing that keeps it from making duplicates is still read.
- **Not measured: a write.** The saving on a whole publish is the figures
  above times the requests saved, an estimate of about 0.2 s for a simple
  product and about 0.9 s for a new variable one. Measuring it means
  creating products on a store, which was not done.
- **Most of the time is WordPress downloading images**, which DropPilot
  cannot shorten from outside. See `docs/CATEGORY_BATCH_IMPORT.md`, "How
  long a batch takes".

## Known limitations

- **Images are sent on create only.** WooCommerce downloads every image URL
  into the media library on each save, so re-sending them would fill the
  merchant's library with copies. Image changes after the first publish are
  made in WordPress for now.
- **Variation images are sent on create only**, for the same reason, and
  only `https` ones.
- **Attributes are only as good as the labels.** A label edited by hand
  into another shape drops the whole product to the single `Option`
  attribute. Attribute names and values are the supplier's words,
  untranslated.
- **No global attributes.** Attributes are created on the product, not as
  site-wide WooCommerce attributes, so they do not feed the store's layered
  navigation filters.
- **One listing request per 100 variations**, plus one batch per 100
  changes. A product with hundreds of variants is slow on shared hosting;
  none was tried.
- **Write permission is not checked in advance.** A read-only key fails at
  the first publish, and the store's own error message is shown.
- **Price and stock do not follow automatically yet.** That is W3.

## Verified

`tests/integration/test_woocommerce_publish.py` uses real Postgres and an
in-memory fake store. It covers:

- create and record;
- an update that does not resend images;
- adoption by SKU after a lost response;
- recreating a product that was deleted in WordPress;
- readiness blocking a wrong currency and zero stock before any write;
- the store's refusal reaching the merchant;
- disconnected and unverified stores being refused;
- members being refused.

Draft mode, in the same file: a draft is created and recorded as not live;
the default still publishes live; a rerun neither duplicates nor sends a
status; a lost draft response is adopted by SKU; a later live publish marks
the listing live; a status the store chose itself (`pending`) is recorded.

`frontend/tests/e2e/woocommerce-publish.spec.ts` checks that choosing a
WooCommerce store routes readiness and publish to the WooCommerce endpoints
and never to Shopify.

The same spec checks that the draft checkbox is offered for a WooCommerce
store only and sends `asDraft: true`.

Variable products: `tests/unit/test_woocommerce_variations.py` (attributes
from labels and every fallback, per-variation price, stock and SKU, reading
a batch answer) and `tests/integration/test_woocommerce_variable_products.py`
(readiness; the parent and one variation per variant; live only after the
variations exist; draft mode; republish updating in place; adoption by SKU
after a lost answer; a disabled variant switched off and brought back; a new
variant added; a merchant's own variation untouched; a refused variation
failing the publish and a retry recovering; simple staying simple, simple
becoming variable, variable staying variable).

The unanswered publish (2026-12-24): `frontend/lib/woocommerce-publish.test.ts`
(which failures leave the outcome unknown, confirmation from the listing, the
wording) and two cases in `frontend/tests/e2e/woocommerce-publish.spec.ts` (an
unanswered first publish confirmed from the listing; an unanswered update
shown as unconfirmed; one request sent in each). The proxy change was run in
`nginx:1.27-alpine` against an upstream that answers after 65 s: the publish
route returned 200, another `/api/` route returned 504 at 60 s, and the
forwarding headers arrived unchanged.

## Not verified

**The longer wait on the production path.** Not checked: that the production
server uses `nginx/conf.d/default.conf` as it is in this repository, and
Cloudflare's own timeout for the plan in use.

A real WooCommerce store. This is an owner item: connect a test site and
publish one simple product and one with several variants.

**For variable products in particular, nothing has met a real site.** The
fake store follows the REST API v3 description of the variations
endpoints. Not established: whether a site accepts product-level
attributes exactly as sent, that `private` hides a variation in every
theme, how a real site orders batch answers (the code refuses, rather than
guesses, if an answer's SKU is not the one sent), and how long a large
batch takes.
