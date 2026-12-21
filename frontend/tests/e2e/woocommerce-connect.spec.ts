import type { Route } from "@playwright/test";

import { expect, test } from "./fixtures/provider-isolation";
import { channelsWorld, mockChannelsApi } from "./helpers/channels-fixture";

/**
 * Track E7 W1 — the WooCommerce card, backend-less. Pins down: the connect
 * form sends exactly the four fields, a connected store is listed, and a
 * member sees the card read-only with no form.
 */

const STORE = {
  id: "55555555-5555-4555-8555-555555555555",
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
};

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

test("an owner connects a WooCommerce store and sees it listed", async ({ page }) => {
  await mockChannelsApi(page, channelsWorld());
  const sent: unknown[] = [];
  let stores: unknown[] = [];
  await page.route("**/api/v1/integrations/woocommerce/stores", (route) => json(route, stores));
  await page.route("**/api/v1/integrations/woocommerce/connect", (route) => {
    sent.push(route.request().postDataJSON());
    stores = [STORE];
    return json(route, STORE, 201);
  });

  await page.goto("/settings/integrations");
  const card = page.getByTestId("channel-woocommerce");
  await expect(card.getByTestId("channel-woocommerce-status")).toHaveText("Not connected");
  await card.getByRole("button", { name: "Connect a WooCommerce store" }).click();
  await card.getByLabel("Store name").fill("Corner Shop");
  await card.getByLabel("Store address").fill("https://shop.example.com");
  await card.getByLabel("Consumer key").fill("ck_" + "a".repeat(40));
  await card.getByLabel("Consumer secret").fill("cs_" + "b".repeat(40));
  await card.getByRole("button", { name: "Connect", exact: true }).click();

  await expect(card.getByTestId("woocommerce-stores")).toContainText("Corner Shop");
  await expect(card.getByTestId("channel-woocommerce-status")).toHaveText("Connected");
  expect(sent).toEqual([
    {
      name: "Corner Shop",
      siteUrl: "https://shop.example.com",
      consumerKey: "ck_" + "a".repeat(40),
      consumerSecret: "cs_" + "b".repeat(40),
    },
  ]);
});

test("a member sees the WooCommerce card read-only", async ({ page }) => {
  await mockChannelsApi(page, channelsWorld({ role: "member" }));
  await page.route("**/api/v1/integrations/woocommerce/stores", (route) => json(route, [STORE]));
  await page.goto("/settings/integrations");
  const card = page.getByTestId("channel-woocommerce");
  await expect(card.getByTestId("woocommerce-stores")).toContainText("Corner Shop");
  await expect(card.getByTestId("channel-woocommerce-read-only")).toBeVisible();
  await expect(card.getByRole("button", { name: /Connect|Disconnect/ })).toHaveCount(0);
});

test("an owner imports a store's recent orders from the card", async ({ page }) => {
  await mockChannelsApi(page, channelsWorld());
  const posted: string[] = [];
  await page.route("**/api/v1/integrations/woocommerce/stores", (route) => json(route, [STORE]));
  await page.route("**/api/v1/integrations/woocommerce/stores/*/orders/import", (route) => {
    posted.push(new URL(route.request().url()).pathname);
    return json(route, { fetched: 3, created: 2, updated: 1 });
  });
  await page.goto("/settings/integrations");
  const card = page.getByTestId("channel-woocommerce");
  await card.getByRole("button", { name: "Import recent orders" }).click();
  await expect(card.getByRole("status")).toHaveText("Imported 3 orders (2 new, 1 updated).");
  expect(posted).toEqual([`/api/v1/integrations/woocommerce/stores/${STORE.id}/orders/import`]);
});

test("an owner turns a store's price and stock updates off and on", async ({ page }) => {
  await mockChannelsApi(page, channelsWorld());
  let store = { ...STORE };
  const sent: unknown[] = [];
  await page.route("**/api/v1/integrations/woocommerce/stores", (route) => json(route, [store]));
  await page.route(`**/api/v1/stores/${STORE.id}`, (route) => {
    if (route.request().method() !== "PATCH") return route.fallback();
    const body = route.request().postDataJSON() as Record<string, boolean>;
    sent.push(body);
    store = { ...store, ...body };
    return json(route, store);
  });

  await page.goto("/settings/integrations");
  const sync = page.getByTestId("channel-woocommerce").getByTestId("woocommerce-sync");
  const prices = sync.getByLabel("Keep prices updated");
  const stock = sync.getByLabel("Keep stock updated");
  await expect(prices).toBeChecked();
  await expect(stock).toBeChecked();

  // click(), not uncheck(): the box is the server's value, so it only changes
  // once the save has answered and the list has been read again.
  await prices.click();
  // The box shows the server's value after the refetch, not a local guess.
  await expect(prices).not.toBeChecked();
  await stock.click();
  await expect(stock).not.toBeChecked();
  await expect(sync).toContainText("DropPilot will not change prices or stock on this store's products.");
  await expect(sync).toContainText("Publishing a product still sends its price and stock once.");

  await prices.click();
  await expect(prices).toBeChecked();
  // One field per request: the other switch is never sent along and reset.
  expect(sent).toEqual([
    { pricingSyncEnabled: false },
    { inventorySyncEnabled: false },
    { pricingSyncEnabled: true },
  ]);
});

test("a member sees the sync switches but cannot change them", async ({ page }) => {
  await mockChannelsApi(page, channelsWorld({ role: "member" }));
  await page.route("**/api/v1/integrations/woocommerce/stores", (route) =>
    json(route, [{ ...STORE, pricingSyncEnabled: false }]),
  );
  await page.goto("/settings/integrations");
  const sync = page.getByTestId("channel-woocommerce").getByTestId("woocommerce-sync");
  await expect(sync.getByLabel("Keep prices updated")).not.toBeChecked();
  await expect(sync.getByLabel("Keep prices updated")).toBeDisabled();
  await expect(sync.getByLabel("Keep stock updated")).toBeDisabled();
});

test("the page does not scroll past the app shell into blank space", async ({ page }) => {
  // Only `main` may scroll. The card's screen-reader-only legend is absolutely
  // positioned, so unless `main` is its containing block it escapes the scroll
  // area and stretches the document below the shell.
  await page.setViewportSize({ width: 1280, height: 500 });
  await mockChannelsApi(page, channelsWorld());
  await page.route("**/api/v1/integrations/woocommerce/stores", (route) => json(route, [STORE]));
  await page.goto("/settings/integrations");
  await expect(page.getByTestId("woocommerce-sync")).toBeAttached();

  const size = await page.evaluate(() => {
    const main = document.getElementById("main-content")!;
    return {
      documentOverflow: document.documentElement.scrollHeight - window.innerHeight,
      mainScrolls: main.scrollHeight > main.clientHeight,
    };
  });
  expect(size.mainScrolls).toBe(true);
  expect(size.documentOverflow).toBe(0);
});
