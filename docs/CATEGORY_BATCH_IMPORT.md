# Category to WooCommerce batch import

Owner request, 2026-12-17. A merchant picks an AliExpress category, sees its
products 25 at a time, ticks up to 25, and uploads them to a connected
WooCommerce store as WooCommerce drafts.

Page: **Import from a category** (`/imports/category`). It is opened from the
"Import from a category" button in the Drafts and Import history headers,
not from the sidebar: the sidebar is full at 1440x900 and a further entry
makes it scroll, which the shell spec forbids. A member can browse; only an
owner or admin can upload.

## Read this first: what is not verified

- **The category listing has never been seen working.** It uses
  `aliexpress.ds.text.search`. Phase 3.7 established only that the method
  answers `rsp_code 00` when `sortBy` is sent, and `NGSELECTION_SEARCH_ERROR`
  when it is not; the answer's body was not kept. The owner's AliExpress
  token was dead while this was built, so no call was made. The request
  parameters and the response fields in the parser come from AliExpress's
  published description of the method, and the test fixture
  (`backend/tests/fixtures/aliexpress/text_search_documented.json`) is
  hand-written from it. The parser may need changing the first time a real
  answer arrives.
- **No real WooCommerce store was used.** The tests use an in-memory fake.
- **`aliexpress.ds.category.get` and the feed methods** were verified live in
  earlier phases and their fixtures are captures.

## Read this second: what a batch does today

On a real workspace, today, a batch **imports every chosen product as a
DropPilot draft and uploads few or none of them to WooCommerce**. Each held
product says why. Two existing rules cause it; neither was changed here.

1. **No selling price.** `aliexpress.ds.product.get` carries no freight
   quote. The pricing calculation refuses to price without one
   (`shipping_cost_unknown`), by design, so a pricing rule never prices an
   import. WooCommerce publishing requires a selling price.
   `TestWithoutAFreightQuote` in
   `backend/tests/integration/test_category_import_api.py` pins this.
2. **One variant only.** WooCommerce publishing takes a product with one
   enabled variant (`woocommerce_multiple_variants`). Most AliExpress
   listings have several.

The products are still imported, so the merchant can open each draft, set a
price in the Pricing tab, leave one variant enabled, and use "Save as a
WooCommerce draft" in Review & publish. The tests that show an upload
succeeding give the imported variant a selling price in the store's currency
directly (the `priced` helper, in place of the rule step) and use a
one-variant payload; they say so.

A third, latent gap was found while testing and **not** fixed, because it is
in the pricing rules and affects every channel: when a rule does price a
variant (at import or through "apply rules to drafts") it writes
`sell_price` but not `sell_price_currency`. Only the Pricing tab writes
both. WooCommerce and eBay read the currency from the variant, so a
rule-priced single-variant product would be refused with
`selling_currency_mismatch` even once a freight source exists.

Both need an owner decision before the batch is useful end to end:

| Gap | Options |
|---|---|
| Price | A freight source (`aliexpress.ds.freight.query`, not integrated); or a pricing-rule option to price with shipping treated as zero when unknown; or let a WooCommerce *draft* be created without a price |
| Variants | WooCommerce variable products (a publisher change of its own) |
| Rule-priced currency | Stamp `sell_price_currency` wherever a rule writes `sell_price` (changes what Shopify's currency check sees, so it needs its own review) |

## Flow

```
categories  ->  products of one category (25)  ->  tick  ->  batch  ->  per-product result
```

| Step | Endpoint | Role |
|---|---|---|
| Categories | `GET /products/category-import/categories` | viewer |
| One page | `GET /products/category-import/products?storeId&categoryId&page` | viewer |
| Feeds (fallback) | `GET /products/category-import/feeds` | viewer |
| One page of a feed | the same products endpoint with `feedName` instead of `categoryId` | viewer |
| Start | `POST /products/category-import/batches` (202) | owner, admin; billing write |
| Progress | `GET /products/category-import/batches/{batchId}` | viewer |

The routes live in the products router. The page goes through
`frontend/services/category-import.ts`.

## Decisions

- **25 is fixed, twice.** The page size is not a parameter, and a batch
  holds at most 25. A merchant who sees a page can upload all of it.
- **Prices are listed in the store's currency, for the store's country.**
  `ImportDestinationService` resolves both from the chosen store, the same
  way the import that follows will.
- **"Already uploaded" means the workspace has the supplier product**, as a
  draft or a product, matched on the AliExpress product id in one
  tenant-scoped query (`ProductRepository.existing_external_ids`). The page
  disables those rows. The control is the server's: a product already there
  when a batch starts is recorded `skipped` and never worked on.
- **No import or publish logic of its own.** A product goes through
  `ProductImportService.import_product` (pricing rules, stock setting, import
  history, all as for a single import) and then
  `WooCommercePublishService.publish(as_draft=True)`. No AI step.
- **Nothing was added to stop later price and stock updates.** The store's
  two sync switches do that (enforced since the working-path fix). The page
  says whether they are on for the chosen store and links to them. A
  per-listing "do not sync" flag was not added: the store switch serves.
- **A refused search is not an empty category.** A refusal from the gateway,
  or a result code other than `00`/`0`/`200` in the body, is
  `aliexpress_category_search_unavailable` (503). The page then offers the
  feed list, through the same products endpoint. Failures about the
  workspace's access to AliExpress (reconnect, not connected, catalogue
  token missing) and transient ones keep their own codes: a feed would fail
  the same way.
- **The fallback is the merchant's choice, not automatic.** A feed is not
  the category the merchant asked for, so the page says the category could
  not be listed and lets them pick a feed.

## The task

`category_import.run(tenant_id, batch_id)`, default queue, queued after the
request commits.

One row per chosen product in `category_import_items` (migration `0059`;
there is no parent table, a batch is the rows sharing a `batch_id`).

| State | Meaning |
|---|---|
| `queued` | not started |
| `processing` | being worked on, or left there by a worker that died |
| `uploaded` | imported and created (or found) in WooCommerce as a draft |
| `needs_attention` | imported as a draft; WooCommerce was not sent it, or refused it. Carries the reason |
| `failed` | not imported. Carries the reason |
| `skipped` | already in the workspace when the batch started |

Per product, three short transactions: mark `processing`; import; upload and
record. The import commits before the store is contacted, so a refused
product is still a draft.

**Idempotent.** Only `queued` and `processing` rows are worked on. The
import updates the existing product. The publisher updates the store product
it already created, found by its listing or, when the first response was
lost, by SKU in the store. A second delivery cannot create a second
WooCommerce product. In draft mode an update sends no status, so a product
the merchant has published in WordPress in the meantime stays published.

**A product's failure is recorded, not raised.** Retrying the task does not
fix a product with several variants. Only a failure to record anything (the
database is unreachable) propagates to `BaseTask`'s retry.

One product at a time: each is AliExpress calls plus several calls to the
merchant's own hosting.

## Known limitations

- Everything under "what is not verified" and "what a batch does today".
- **A batch can stay "in progress".** If the broker is unreachable when the
  request commits, the rows stay `queued`; if the task fails all its retries
  mid-batch, a row stays `processing`. Nothing sweeps them. Starting again is
  safe (nothing is duplicated), and products already imported show as
  "Already uploaded".
- **No list of past batches.** Progress is shown for the batch just started
  and is lost on leaving the page. The imports are in Import history; the
  drafts are in Drafts.
- **No cancel.** At most 25 products.
- **Categories are fetched from AliExpress on each visit** (cached in the
  browser for an hour), not stored.
- **`hasNext` for a feed is a guess**: a full page is taken to mean there is
  another.
- **Search results are sorted by orders, descending**, and that is not
  configurable. Without `sortBy` the method refused in Phase 3.7.
- **The rating and order count may be empty.** They are shown when the
  answer carries them.

## Tests

- `backend/tests/unit/test_category_import.py`: the parser on the documented
  shape and on broken shapes; refusal detection; the 25 limit; tenant
  predicates on every query including the bulk state update; failure text;
  task registration and after-commit queueing.
- `backend/tests/integration/test_category_import_api.py`: real Postgres via
  migrations, mocked AliExpress transport, in-memory WooCommerce. The task is
  driven through its coroutine on the test's loop with savepoints standing in
  for its transactions; Celery's synchronous entry point and the broker are
  not exercised.
- `frontend/tests/e2e/category-import.spec.ts`: the page against a mocked API.
