import { expect, test } from "./fixtures/provider-isolation";
import {
  DEMO_PRODUCT_ID,
  mockPublishReadiness,
  mockShopifyStoresResponse,
  openMockedEditor,
} from "./helpers/editor-fixture";

/**
 * Track E7 W2 — Review & publish with a WooCommerce store, backend-less.
 * Pins down: choosing a WooCommerce store routes readiness and publish to
 * the WooCommerce endpoints, and nothing goes to Shopify.
 */

const WOO_STORE_ID = "58585858-5858-4858-8858-585858585858";

test("a WooCommerce store uses the WooCommerce readiness and publish endpoints", async ({
  page,
}) => {
  await openMockedEditor(page);
  const calls: string[] = [];
  const stores = mockShopifyStoresResponse();
  stores.items.push({
    ...stores.items[0],
    id: WOO_STORE_ID,
    name: "Corner Shop",
    slug: "woo-shop-example-com",
    platform: "woocommerce",
    currency: "GBP",
    settings: {},
  });
  await page.route("**/api/v1/stores**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(stores) }),
  );
  await page.route("**/api/v1/integrations/*/publish-readiness", async (route) => {
    calls.push(`readiness:${new URL(route.request().url()).pathname}`);
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(
        mockPublishReadiness({ channel: "woocommerce", storeId: WOO_STORE_ID }),
      ),
    });
  });
  const published: Array<Record<string, unknown>> = [];
  await page.route("**/api/v1/integrations/woocommerce/publish", async (route) => {
    calls.push("publish:woocommerce");
    published.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        message: "Published to WooCommerce product 101.",
        listingId: "77777777-7777-4777-8777-777777777777",
        externalProductId: "101",
        storefrontUrl: "https://shop.example.com/p/101",
        updated: false,
        contentSource: "product",
        contentVersionId: null,
      }),
    });
  });

  await page.goto(`/drafts/${DEMO_PRODUCT_ID}?tab=publishing`);
  const select = page.getByTestId("publish-store-select");
  await expect(select).toBeVisible({ timeout: 30_000 });
  await select.selectOption(WOO_STORE_ID);
  await expect
    .poll(() => calls.some((c) => c.endsWith("/integrations/woocommerce/publish-readiness")))
    .toBe(true);

  await page.getByRole("button", { name: "Publish to Store" }).first().click();

  await expect.poll(() => calls.includes("publish:woocommerce")).toBe(true);
  await expect(page.getByText("Published to WooCommerce product 101.").first()).toBeVisible();
  expect(calls.some((c) => c.includes("/integrations/shopify/"))).toBe(false);
  // Live is the default: the draft option is offered but not sent unless ticked.
  expect(published[0]).not.toHaveProperty("asDraft");
});

test("a WooCommerce store can receive the product as a WooCommerce draft", async ({ page }) => {
  await openMockedEditor(page);
  const sent: Array<Record<string, unknown>> = [];
  const stores = mockShopifyStoresResponse();
  stores.items.push({
    ...stores.items[0],
    id: WOO_STORE_ID,
    name: "Corner Shop",
    slug: "woo-shop-example-com",
    platform: "woocommerce",
    currency: "GBP",
    settings: {},
  });
  await page.route("**/api/v1/stores**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(stores) }),
  );
  await page.route("**/api/v1/integrations/*/publish-readiness", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(mockPublishReadiness({ channel: "woocommerce", storeId: WOO_STORE_ID })),
    }),
  );
  await page.route("**/api/v1/integrations/woocommerce/publish", async (route) => {
    sent.push(route.request().postDataJSON() as Record<string, unknown>);
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        message: "Saved to WooCommerce as draft product 101.",
        listingId: "77777777-7777-4777-8777-777777777777",
        externalProductId: "101",
        storefrontUrl: null,
        adminUrl: "https://shop.example.com/wp-admin/post.php?post=101&action=edit",
        onlineStorePublished: false,
        updated: false,
        contentSource: "product",
        contentVersionId: null,
      }),
    });
  });

  await page.goto(`/drafts/${DEMO_PRODUCT_ID}?tab=publishing`);
  const select = page.getByTestId("publish-store-select");
  await expect(select).toBeVisible({ timeout: 30_000 });
  // The option belongs to WooCommerce only: it is not offered for Shopify.
  await expect(page.getByTestId("woocommerce-as-draft")).toHaveCount(0);
  await select.selectOption(WOO_STORE_ID);

  const option = page.getByTestId("woocommerce-as-draft");
  await expect(option).toBeVisible();
  await option.getByRole("checkbox").check();
  await page.getByRole("button", { name: "Save as WooCommerce draft" }).first().click();

  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toMatchObject({ productId: DEMO_PRODUCT_ID, storeId: WOO_STORE_ID, asDraft: true });
  await expect(page.getByText("Saved to WooCommerce as draft product 101.").first()).toBeVisible();
});

/**
 * A publish that gets no answer (2026-12-24). The publish runs inside the
 * request and can outlast every timeout in front of it; production showed
 * 218 of 1,116 reported as failed that had usually succeeded. The editor now
 * reads the listing back instead of assuming failure.
 */

const WOO_LISTING = {
  id: "77777777-7777-4777-8777-777777777777",
  storeId: WOO_STORE_ID,
  productId: DEMO_PRODUCT_ID,
  externalProductId: "4821",
  externalHandle: null,
  externalGraphqlId: null,
  shopDomain: null,
  storefrontUrl: "https://shop.example.com/p/4821",
  adminUrl: "https://shop.example.com/wp-admin/post.php?post=4821&action=edit",
  onlineStorePublished: true,
  status: "synced",
  lastSyncedAt: "2026-12-24T09:00:00Z",
  lastError: null,
  publishedAt: "2026-12-24T09:00:00Z",
  lastFailedSyncAt: null,
  contentSource: "product",
  contentVersionId: null,
};

async function openWithWooStore(
  page: import("@playwright/test").Page,
  listings: () => unknown[],
): Promise<{ publishAttempts: () => number }> {
  await openMockedEditor(page);
  const stores = mockShopifyStoresResponse();
  stores.items.push({
    ...stores.items[0],
    id: WOO_STORE_ID,
    name: "Corner Shop",
    slug: "woo-shop-example-com",
    platform: "woocommerce",
    currency: "GBP",
    settings: {},
  });
  await page.route("**/api/v1/stores**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(stores) }),
  );
  await page.route("**/api/v1/integrations/*/publish-readiness", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(mockPublishReadiness({ channel: "woocommerce", storeId: WOO_STORE_ID })),
    }),
  );
  await page.route("**/api/v1/drafts/*/listings", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(listings()),
    }),
  );
  let attempts = 0;
  // The connection drops with no response, as it does when a proxy or the
  // browser stops waiting.
  await page.route("**/api/v1/integrations/woocommerce/publish", async (route) => {
    attempts += 1;
    await route.abort("timedout");
  });

  await page.goto(`/drafts/${DEMO_PRODUCT_ID}?tab=publishing`);
  const select = page.getByTestId("publish-store-select");
  await expect(select).toBeVisible({ timeout: 30_000 });
  await select.selectOption(WOO_STORE_ID);
  return { publishAttempts: () => attempts };
}

test("an unanswered first publish is confirmed from the listing, not reported as failed", async ({
  page,
}) => {
  let created = false;
  const { publishAttempts } = await openWithWooStore(page, () => (created ? [WOO_LISTING] : []));
  // The store finishes the product although the browser never hears back.
  await page.route("**/api/v1/integrations/woocommerce/publish", async (route) => {
    created = true;
    await route.fallback();
  });

  await page.getByTestId("publish-to-store").first().click();

  await expect(page.getByText("Published to WooCommerce product 4821.").first()).toBeVisible({
    timeout: 20_000,
  });
  await expect(page.getByTestId("publish-error")).toHaveCount(0);
  // Read back, not sent again: one attempt reached the server.
  expect(publishAttempts()).toBe(1);
});

test("an unanswered update is reported as unconfirmed, never as failed", async ({ page }) => {
  const { publishAttempts } = await openWithWooStore(page, () => [WOO_LISTING]);

  await page.getByTestId("publish-to-store").first().click();

  const notice = page.getByTestId("publish-notice").first();
  await expect(notice).toContainText("could not confirm this update", { timeout: 20_000 });
  await expect(notice).toContainText("never creates a second one");
  await expect(page.getByTestId("publish-error")).toHaveCount(0);
  expect(publishAttempts()).toBe(1);
});
