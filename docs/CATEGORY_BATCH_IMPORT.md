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

- **The category listing was first run live on 2026-12-18** (production,
  owner's workspace, `aliexpress.ds.text.search`, GB / GBP). The parser read
  the real answers correctly. Two things were measured and fixed:
  - A **top-level category alone is refused** with `RECOMMEND_ERROR`
    (Pet Products, 100006664). The same category with its own name as
    `keyWord` answered 5,286 products, paged to at least page 40. A
    `RECOMMEND_ERROR` is now retried once with the category's name as the
    keyword, which is kept for the following pages. A keyword search
    matches titles, so it may miss products in the category whose title
    does not contain the name.
  - **AliExpress returns at most 20 per page** whatever `pageSize` asks for
    (21, 24 and 25 gave 20; 50 was refused), and `pageIndex` counts its own
    pages. A page of 25 is now cut from the one or two AliExpress pages that
    cover it; consecutive pages neither skip nor repeat a product.
  The test fixture (`backend/tests/fixtures/aliexpress/text_search_documented.json`)
  is still hand-written; the paging tests use a fake that pages as measured.
- **No real WooCommerce store was used.** The tests use an in-memory fake.
- **`aliexpress.ds.category.get` and the feed methods** were verified live in
  earlier phases and their fixtures are captures.

## Read this second: what a batch does today

A batch imports every chosen product as a DropPilot draft and then uploads it
to WooCommerce as a WooCommerce draft **if every enabled variant has a
selling price in the store's currency**. A product that does not is held,
and says why.

1. **The selling price depends on one pricing-rule option.**
   `aliexpress.ds.product.get` carries no freight quote, and a pricing rule
   refuses to price without one (`shipping_cost_unknown`). That is still the
   default. A rule with **Treat unknown shipping as zero** turned on (Global
   Rules, off by default; owner decision 2026-12-17) prices the import from
   its item cost alone, so the batch uploads it. Shipping then comes out of
   the merchant's margin, and the draft, the price preview and Review &
   publish all say the price assumed zero shipping. See
   `docs/dsers-parity/M3A_GLOBAL_PRICING_RULES.md` section 6a.
   `TestWithoutAFreightQuote` in
   `backend/tests/integration/test_category_import_api.py` pins both
   outcomes with the real mapper and the real pricing step.
2. **The price must be in the store's currency.** A rule does no currency
   conversion: it prices in the currency of the supplier cost. The import
   asks AliExpress for the store's currency, so the two normally agree. When
   they do not, the upload is held with `selling_currency_mismatch`.
3. **Several variants are uploaded as a variable product** (owner decision
   2026-12-17): one WooCommerce variation per enabled variant, each with its
   own price, stock, SKU and image, and the colour/size options as the
   product's attributes. A one-variant product is a simple product, as
   before. Detail and limits: `docs/track-e/E7_W2_WOOCOMMERCE_PUBLISH.md`.
   Every variant the import brings in is enabled, so every one must be
   priced; a rule prices them all or holds the draft.

A held product is still imported, so the merchant can open the draft, set
prices in the Pricing tab (or disable the variants they do not want), and
use "Save as a WooCommerce draft" in Review & publish.

Fixed with the option: a rule that priced a variant (at import or through
"apply rules to drafts") wrote `sell_price` and no `sell_price_currency`, so
WooCommerce refused every rule-priced draft with `selling_currency_mismatch`.
The rule now stamps the currency it priced in.

The tests of the upload leg that are not about pricing still give the
imported variant a price directly (the `priced` helper) and say so.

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
request commits. Its own time limits: 20 minutes soft, 22 minutes hard (see
"Time limits" below). `category_import.sweep` runs every ten minutes and
settles batches a task left unfinished (see "Interrupted batches").

One row per chosen product in `category_import_items` (migration `0059`;
there is no parent table, a batch is the rows sharing a `batch_id`).

| State | Meaning |
|---|---|
| `queued` | not started |
| `processing` | being worked on, or left there by a worker that died. The task never picks such a row up; the sweep settles it |
| `uploaded` | imported and created (or found) in WooCommerce as a draft |
| `needs_attention` | imported as a draft; WooCommerce was not sent it, or refused it. Carries the reason |
| `failed` | not imported. Carries the reason |
| `skipped` | already in the workspace when the batch started |

A product AliExpress refuses because its quota is spent is **not** `failed`.
The row goes back to `queued`, the task stops there without asking for the
products after it, and it is run again after the wait (see "When AliExpress
itself refuses for quota" in `ALIEXPRESS_INTEGRATION.md`). Only when the task
has used all 12 waits are the remaining rows closed as `failed` with
`aliexpress_rate_limited`, so a batch never stays in progress for that reason.

The wait and the sweep do not collide. A waiting row is `queued`, not
`processing`, and each attempt changes it, at most 15 minutes apart, so the
batch is never quiet for the sweep's 30 minutes. If the rescheduled task is
lost, the sweep finds the batch quiet and sends it again like any other
queued batch. All 12 waits take about 2 hours 15 minutes, inside the 6-hour
window after which the sweep fails a row instead of resuming it.

Per product, three short transactions: mark `processing`; import; upload and
record. The import commits before the store is contacted, so a refused
product is still a draft.

**Idempotent.** Only `queued` rows are started, and a row is taken with one
conditional UPDATE (`queued` to `processing`), so two deliveries of the same
batch never work on the same product. The import updates the existing
product. The publisher updates the store product it already created, found
by its listing or by SKU in the store. In draft mode an update sends no
status, so a product the merchant has published in WordPress in the meantime
stays published.

Until 2026-12-24 a redelivered task also redid `processing` rows at once.
That was the one way to a duplicate: the first delivery's write could still
be running in the store when the second looked for the SKU and found
nothing (production, 2026-12-18, duplicated variations after a timed-out
write). A `processing` row is now left for the sweep.

**A product's failure is recorded, not raised.** Retrying the task does not
fix a product with several variants. Only a failure to record anything (the
database is unreachable) propagates to `BaseTask`'s retry.

One product at a time: each is AliExpress calls plus several calls to the
merchant's own hosting.

### Time limits

The task ran under the worker's defaults, 300 s soft and 360 s hard, against
a median batch of 266 s. A batch on a slow day was killed part-way. A task
killed at the hard limit is acknowledged, not delivered again, so its rows
stayed as they were: one `processing`, the rest `queued`. That is the shape
of the 24 rows found stuck in production on 2026-12-24 (1 `processing`, 23
`queued`). The cause is inferred from the limits and that shape; the worker
logs for those batches were not read.

Also, the soft limit was caught by the `except Exception` that records a
product's failure. The product in hand was recorded as failed with "Something
went wrong", and the task carried on into the hard limit.

Now:

- **20 minutes soft, 22 minutes hard.** 25 products at the 95th percentile
  (19.8 s) are about 500 s, and this leaves room for store writes that run
  to their 180 s timeout. The ceiling is RabbitMQ: the delivery is
  acknowledged when the task ends, and a consumer holding one for 30 minutes
  has its channel closed.
- **At the soft limit** the product in hand is closed with a reason and the
  rest of the batch is queued as a new task. With a draft saved the product
  becomes `needs_attention` (`upload_interrupted`), because the store may
  have it. Without one it becomes `failed` (`import_timed_out`); the store
  was never contacted. Each such task closes at least one product, so a
  batch cannot circulate for ever.

### Interrupted batches

`category_import.sweep` runs every ten minutes. It goes through the trial
and active workspaces one at a time, each under its own tenant context, and
looks for batches that have unfinished rows and that nothing has changed for
**30 minutes**. That is longer than the task's hard limit, so such a batch
has no task alive, and any write the dead task had open in the store has
ended.

| Row | What the sweep does | Why |
|---|---|---|
| `processing`, draft saved | `needs_attention`, code `upload_interrupted` | The upload may have reached the store. It is not sent again unasked |
| `processing`, no draft | back to `queued`; the batch is queued again | The import never committed and the store is only contacted after it does |
| `queued` | the batch is queued again | Nothing was done for it |
| either of the last two, created more than 6 hours ago | `failed`, code `import_interrupted` | Products should not appear in a store days after they were asked for, and a batch that keeps dying has to stop being resumed |

- A product marked `upload_interrupted` can be sent from its draft by hand.
  The publisher looks it up in the store by SKU first, so a product the
  store already has is updated, not created again.
- A batch queued again is marked as touched, so it is sent once per 30
  minutes, not on every run while its message waits behind a busy queue.
- Every change is a conditional UPDATE on the state it expects. A row a task
  finished a moment earlier is not overwritten.
- **Tenant safety.** The sweep adds no unscoped repository. Workspaces are
  read from the `tenants` table (`TenantRepository.active_ids`, ids only);
  the rows are read and changed through the tenant-scoped
  `CategoryImportItemRepository`. Trade-off: one grouped query per workspace
  every ten minutes, where a cross-tenant query would be one in total. That
  query would need a class on the closed list in CLAUDE.md §4.
- At most 50 stalled batches per workspace per run.

## How long a batch takes

Measured on production from the rows' own timestamps (`started_at`,
`finished_at`, and the import history), 1,251 uploaded products on
2026-12-18 and 19, fulfilldesire.com:

| | Median | 95th percentile |
|---|---|---|
| A batch of 25 | 266 s | (see the note on interrupted batches) |
| One simple product | 6.8 s | 12.2 s |
| One product with variants (7 on average) | 10.3 s | 19.8 s |
| of which the AliExpress import | 0.45 s | 1.4 s |
| of which the WooCommerce upload | 6.0 s simple, 9.7 s with variants | 11.5 s, 19.3 s |

- **Over 90% of the time is the WooCommerce upload**, and most of that is
  WordPress downloading the product's images (six on average) inside the
  create request.
- **Batches that took hours were interrupted, not slow.** 414 products
  started between 06:00 and 07:00 on 2026-12-18 finished up to 2.4 hours
  later. The server was redeployed four times that morning and a task cut
  short is delivered again; that this is the cause is inferred from the
  deploy times, the worker logs for those hours are gone.
- Since 2026-12-22 the store calls of one product share a connection and a
  new product's variations are not listed first, an estimated 0.2 to 0.9 s
  per product (see `docs/track-e/E7_W2_WOOCOMMERCE_PUBLISH.md`). Not yet
  measured on a real batch.

## Known limitations

- Everything under "what is not verified" and "what a batch does today".
- **An interrupted batch waits up to about 40 minutes.** 30 quiet minutes
  before it counts as stalled, and up to ten more for the next sweep. Until
  then the page shows it in progress.
- **An interrupted upload is not finished automatically.** The one product
  that was being uploaded when a worker died ends as `needs_attention` and
  has to be sent from its draft by hand. This is deliberate; see
  "Interrupted batches".
- **A product whose upload was interrupted shows as "Already uploaded" when
  the page is browsed again**, because its draft exists. It is not offered
  for a new batch.
- **The sweep was tested on real Postgres with a faked store, not under a
  broker.** That the soft time limit reaches the task as described was
  tested by raising it in a unit test, not by a worker timing out.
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
  task registration and after-commit queueing; that the task waits for a
  spent quota only while it has waits left.
- `backend/tests/unit/test_category_import_sweep.py`: the tenant predicate on
  every new query and bulk UPDATE; the limits and how they relate; the soft
  limit not being recorded as a product's failure; the task closing the
  product in hand and queueing only what is left; the sweep's schedule, its
  per-workspace context, and one workspace's failure not stopping the rest.
- `backend/tests/integration/test_category_import_api.py`: real Postgres via
  migrations, mocked AliExpress transport, in-memory WooCommerce. The task is
  driven through its coroutine on the test's loop with savepoints standing in
  for its transactions; Celery's synchronous entry point and the broker are
  not exercised. Covers the sweep on real rows: a batch never picked up, a
  product interrupted before and after its draft was saved, rows stuck for
  days, a batch still being worked on, another workspace's batch, two
  deliveries taking one product, and the time limit.
- `frontend/tests/e2e/category-import.spec.ts`: the page against a mocked API.
