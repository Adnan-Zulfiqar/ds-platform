import type { Page, Route } from "@playwright/test";

import { expect, test } from "./fixtures/provider-isolation";
import { channelsWorld, mockChannelsApi } from "./helpers/channels-fixture";

/**
 * Category to WooCommerce, backend-less. Every API answer here is a mock, so
 * this pins down what the page sends and shows. It says nothing about what
 * AliExpress or a WooCommerce store really answer.
 */

const STORE_ID = "55555555-5555-4555-8555-555555555555";
const BATCH_ID = "77777777-7777-4777-8777-777777777777";

function store(overrides: Record<string, unknown> = {}) {
  return {
    id: STORE_ID,
    name: "Corner Shop",
    slug: "woo-shop-example-com",
    platform: "woocommerce",
    status: "connected",
    storefrontUrl: "https://shop.example.com",
    externalStoreId: "shop.example.com",
    currency: "GBP",
    currencyLastSyncedAt: new Date().toISOString(),
    timezone: "UTC",
    settings: {},
    inventorySyncEnabled: true,
    pricingSyncEnabled: true,
    orderSyncEnabled: true,
    lastSyncAt: null,
    lastActivityAt: null,
    lastError: null,
    healthScore: 100,
    createdAt: new Date().toISOString(),
    updatedAt: new Date().toISOString(),
    ...overrides,
  };
}

const CATEGORIES = [
  { id: 2, name: "Food", parentId: null },
  { id: 200183144, name: "Canned Food", parentId: 2 },
  { id: 15, name: "Home & Garden", parentId: null },
];

function product(n: number, overrides: Record<string, unknown> = {}) {
  return {
    externalId: String(1005006000000000 + n),
    title: `Product ${n}`,
    imageUrl: null,
    price: "4.10",
    currency: "GBP",
    orders: 120 + n,
    rating: "4.8",
    alreadyUploaded: false,
    productId: null,
    ...overrides,
  };
}

function listing(page: number, source: "category" | "feed" = "category") {
  const first = (page - 1) * 25 + 1;
  return {
    items: Array.from({ length: 25 }, (_, index) =>
      product(first + index, page === 1 && index === 1
        ? { alreadyUploaded: true, productId: "99999999-9999-4999-8999-999999999999" }
        : {}),
    ),
    page,
    pageSize: 25,
    hasNext: page < 3,
    source,
  };
}

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

async function mockPage(page: Page, options: { role?: "owner" | "member"; stores?: unknown[] } = {}) {
  await mockChannelsApi(page, channelsWorld({ role: options.role ?? "owner" }));
  await page.route("**/api/v1/integrations/woocommerce/stores", (route) =>
    json(route, options.stores ?? [store()]),
  );
  await page.route("**/api/v1/products/category-import/categories", (route) =>
    json(route, CATEGORIES),
  );
  const listed: URL[] = [];
  await page.route("**/api/v1/products/category-import/products?*", (route) => {
    const url = new URL(route.request().url());
    listed.push(url);
    return json(route, listing(Number(url.searchParams.get("page") ?? "1")));
  });
  return listed;
}

async function chooseCategory(page: Page) {
  await page.goto("/imports/category");
  await page.getByTestId("category-import-parent").selectOption({ label: "Food" });
}

test("a category is listed 25 at a time and Next 25 stays in the same category", async ({ page }) => {
  const listed = await mockPage(page);
  await chooseCategory(page);

  const rows = page.getByTestId("category-import-products").getByRole("listitem");
  await expect(rows).toHaveCount(25);
  await expect(page.getByTestId("category-import-count")).toContainText("page 1");

  await page.getByTestId("category-import-child").selectOption({ label: "Canned Food" });
  await expect(page.getByTestId("category-import-count")).toContainText("page 1");
  await page.getByTestId("category-import-next").click();
  await expect(page.getByTestId("category-import-product-1005006000000026")).toBeVisible();

  const last = listed[listed.length - 1];
  expect(last.searchParams.get("categoryId")).toBe("200183144");
  expect(last.searchParams.get("page")).toBe("2");
  expect(last.searchParams.get("storeId")).toBe(STORE_ID);
  expect(last.searchParams.get("feedName")).toBeNull();
});

test("a product the workspace already has is marked and cannot be ticked", async ({ page }) => {
  await mockPage(page);
  await chooseCategory(page);

  const row = page.getByTestId("category-import-product-1005006000000002");
  await expect(row).toContainText("Already uploaded");
  await expect(row.getByRole("checkbox")).toBeDisabled();
  await expect(
    page.getByTestId("category-import-product-1005006000000001").getByRole("checkbox"),
  ).toBeEnabled();
});

test("ticked products are uploaded and each one's result is shown", async ({ page }) => {
  await mockPage(page);
  const sent: unknown[] = [];
  let polls = 0;
  const queued = {
    batchId: BATCH_ID,
    storeId: STORE_ID,
    total: 3,
    completed: 0,
    finished: false,
    items: [1, 3, 4].map((n) => ({
      externalId: String(1005006000000000 + n),
      title: `Product ${n}`,
      imageUrl: null,
      state: "queued",
      productId: null,
      storeProductId: null,
      adminUrl: null,
      errorCode: null,
      errorMessage: null,
    })),
  };
  const finished = {
    ...queued,
    completed: 3,
    finished: true,
    items: [
      {
        ...queued.items[0],
        state: "uploaded",
        productId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        storeProductId: "101",
        adminUrl: "https://shop.example.com/wp-admin/post.php?post=101&action=edit",
      },
      {
        ...queued.items[1],
        state: "needs_attention",
        productId: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        errorCode: "woocommerce_multiple_variants",
        errorMessage: "WooCommerce publishing supports one variant for now.",
      },
      {
        ...queued.items[2],
        state: "failed",
        errorCode: "aliexpress_product_unavailable",
        errorMessage: "This AliExpress listing is unavailable.",
      },
    ],
  };
  await page.route("**/api/v1/products/category-import/batches", (route) => {
    sent.push(route.request().postDataJSON());
    return json(route, queued, 202);
  });
  await page.route(`**/api/v1/products/category-import/batches/${BATCH_ID}`, (route) => {
    polls += 1;
    return json(route, polls > 1 ? finished : queued);
  });

  await chooseCategory(page);
  for (const n of [1, 3, 4]) {
    await page
      .getByTestId(`category-import-product-${1005006000000000 + n}`)
      .getByRole("checkbox")
      .check();
  }
  await expect(page.getByTestId("category-import-count")).toContainText("3 of 25 selected");
  await page.getByTestId("category-import-upload").click();

  await expect(page.getByTestId("category-import-progress")).toContainText("Upload finished");
  await expect(page.getByTestId("category-import-progress-count")).toHaveText("3 of 3 done");
  const uploaded = page.getByTestId("category-import-result-1005006000000001");
  await expect(uploaded).toContainText("Uploaded as draft");
  await expect(uploaded.getByRole("link", { name: "Open in WordPress" })).toHaveAttribute(
    "href",
    "https://shop.example.com/wp-admin/post.php?post=101&action=edit",
  );
  const held = page.getByTestId("category-import-result-1005006000000003");
  await expect(held).toContainText("Imported, not uploaded");
  await expect(held).toContainText("WooCommerce publishing supports one variant for now.");
  await expect(held.getByRole("link", { name: "Open the draft" })).toHaveAttribute(
    "href",
    "/drafts/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
  );
  await expect(page.getByTestId("category-import-result-1005006000000004")).toContainText(
    "Not imported",
  );

  expect(sent).toEqual([
    {
      storeId: STORE_ID,
      items: [1, 3, 4].map((n) => ({
        externalId: String(1005006000000000 + n),
        title: `Product ${n}`,
        imageUrl: null,
      })),
    },
  ]);
});

test("no more than 25 products can be ticked", async ({ page }) => {
  await mockPage(page);
  await chooseCategory(page);
  await page.getByTestId("category-import-next").click();
  await expect(page.getByTestId("category-import-product-1005006000000026")).toBeVisible();
  for (let n = 26; n <= 50; n += 1) {
    await page
      .getByTestId(`category-import-product-${1005006000000000 + n}`)
      .getByRole("checkbox")
      .check();
  }
  await expect(page.getByTestId("category-import-count")).toContainText("25 of 25 selected");

  await page.getByTestId("category-import-next").click();
  await expect(page.getByTestId("category-import-product-1005006000000051")).toBeVisible();
  await expect(
    page.getByTestId("category-import-product-1005006000000051").getByRole("checkbox"),
  ).toBeDisabled();
});

test("when AliExpress will not list the category, a supplier feed is offered instead", async ({
  page,
}) => {
  await mockPage(page);
  const listed: URL[] = [];
  await page.route("**/api/v1/products/category-import/products?*", (route) => {
    const url = new URL(route.request().url());
    listed.push(url);
    if (url.searchParams.get("feedName")) return json(route, listing(1, "feed"));
    return json(
      route,
      {
        code: "aliexpress_category_search_unavailable",
        message:
          "AliExpress did not list the products of this category. Try another category, or choose a supplier feed instead.",
        details: [],
        requestId: "req-1",
      },
      503,
    );
  });
  await page.route("**/api/v1/products/category-import/feeds", (route) =>
    json(route, ["DS bestseller", "DS new arrival"]),
  );

  await chooseCategory(page);
  const notice = page.getByTestId("category-import-search-unavailable");
  await expect(notice).toContainText("AliExpress did not list the products of this category");
  await notice.getByRole("button", { name: "Choose a supplier feed" }).click();
  await page.getByTestId("category-import-feed").selectOption("DS bestseller");

  await expect(page.getByTestId("category-import-products").getByRole("listitem")).toHaveCount(25);
  const last = listed[listed.length - 1];
  expect(last.searchParams.get("feedName")).toBe("DS bestseller");
  expect(last.searchParams.get("categoryId")).toBeNull();
});

test("the page says later price and stock updates are on, and links to the store's switches", async ({
  page,
}) => {
  await mockPage(page);
  await page.goto("/imports/category");

  const notice = page.getByTestId("category-import-sync-notice");
  await expect(notice).toContainText("price and stock updates are on");
  await expect(page.getByTestId("category-import-sync-link")).toHaveAttribute(
    "href",
    `/settings/integrations#woocommerce-sync-${STORE_ID}`,
  );
});

test("with both switches off the page says the products will be left alone", async ({ page }) => {
  await mockPage(page, {
    stores: [store({ pricingSyncEnabled: false, inventorySyncEnabled: false })],
  });
  await page.goto("/imports/category");
  await expect(page.getByTestId("category-import-sync-notice")).toContainText(
    "price and stock updates are off",
  );
});

test("a member can look but not upload", async ({ page }) => {
  await mockPage(page, { role: "member" });
  await chooseCategory(page);
  await expect(
    page.getByTestId("category-import-product-1005006000000001").getByRole("checkbox"),
  ).toBeDisabled();
  await expect(page.getByTestId("category-import-upload")).toBeDisabled();
  await expect(page.getByTestId("category-import")).toContainText(
    "Only an owner or admin can upload products.",
  );
});

test("the page is reached from the Drafts header", async ({ page }) => {
  await mockPage(page);
  await page.goto("/drafts");
  await page.getByTestId("import-from-category-link").click();
  await expect(page).toHaveURL(/\/imports\/category$/);
  await expect(page.getByRole("heading", { name: "Import from a category" })).toBeVisible();
});

test("without a WooCommerce store the page asks for one", async ({ page }) => {
  await mockPage(page, { stores: [] });
  await page.goto("/imports/category");
  await expect(page.getByText("Connect a WooCommerce store first")).toBeVisible();
  await expect(page.getByRole("link", { name: "Open Integrations" })).toHaveAttribute(
    "href",
    "/settings/integrations",
  );
});
